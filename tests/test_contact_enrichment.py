"""engine/contact_enrichment.py: the agent / company contact waterfall (Hunter, Serper, Tavily, robots-checked Jina / Firecrawl pages,
the 4-provider verifier), its address rules, its budgets and its caches.

Everything is offline: free_lead_sourcing._http (the one request seam) is a fake web, robots.txt and the verifier are stubs, every file
lives under tmp_path, and every name, domain, address and phone below is invented (.test domains, 555-01xx numbers).
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import requests

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=ET)
HUNTER = "https://api.hunter.io/v2"
KEYS = {"HUNTER_API_KEY": "hunterkey-SECRET-1111", "SERPER_API_KEY": "serperkey-SECRET-2222", "TAVILY_API_KEY": "tvly-SECRET-3333",
        "JINA_API_KEY": "jina_SECRET-4444", "FIRECRAWL_API_KEY": "fc-SECRET-5555"}
AGENT, BROKERAGE, OFFICE = "Quinn Sample", "Samplecrest Realty", "samplecrest.test"
PROFILE = "https://www.samplecrest.test/agents/quinn-sample"
FILLER = " Local real estate help for buyers and sellers across the region, every day of the week. " * 4


class Resp:
    def __init__(self, status: int = 200, data=None, headers=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


def entry(email, *, score=90, provenance="found", source=PROFILE, first="Quinn", last="Sample", kind="personal"):
    """A Hunter finder / domain-search entry."""
    src = [{"domain": source.split("/")[2], "uri": source}] if source else []
    return {"email": email, "value": email, "score": score, "confidence": score, "provenance": provenance, "type": kind,
            "first_name": first, "last_name": last, "sources": src}


def organic(*rows):
    """A Serper answer: (link, title, snippet) rows."""
    return {"organic": [{"link": link, "title": title, "snippet": snippet} for link, title, snippet in rows], "credits": 1}


class FakeWeb:
    """Every provider the module may call, answered from the test's own tables; anything else fails the test."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.hunter_credits: float | None = 40
        self.finder: dict | int | None = None
        self.domain_search: dict[str, dict | int] = {}
        self.serper: dict | int | None = None
        self.tavily: dict | int | None = None
        self.tavily_usage = {"key": {"usage": 10, "limit": 1000}, "account": {"plan_usage": 10, "plan_limit": 1000}}
        self.jina: dict[str, str | int] = {}
        self.jina_warning: dict[str, str] = {}                  # url -> the warning Jina adds when the SITE answered it with an error
        self.jina_tokens = 1000
        self.firecrawl: dict[str, str | int] = {}
        self.firecrawl_status: dict[str, int] = {}              # url -> the page's own status in Firecrawl's metadata (default 200)
        self.firecrawl_credits: float = 900
        self.disallow: set[str] = set()

    def hits(self, fragment: str) -> list[tuple[str, str, dict]]:
        return [c for c in self.calls if fragment in c[1]]

    @staticmethod
    def _answer(value, default):
        if isinstance(value, int):
            return Resp(value, {"error": "refused"})
        if isinstance(value, Exception):
            raise value
        return Resp(200, value if value is not None else default)

    def __call__(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if url == f"{HUNTER}/account":
            return Resp(200, {"data": {"email": "owner@example.test", "requests": {"credits": {"remaining": self.hunter_credits}}}})
        if url == f"{HUNTER}/email-finder":
            return self._answer(self.finder, {"data": None})
        if url == f"{HUNTER}/domain-search":
            return self._answer(self.domain_search.get(kw["params"]["domain"]), {"data": {"accept_all": False, "emails": []}})
        if url == "https://google.serper.dev/search":
            return self._answer(self.serper, {"organic": []})
        if url == "https://api.tavily.com/search":
            return self._answer(self.tavily, {"results": []})
        if url == "https://api.tavily.com/usage":
            return Resp(200, self.tavily_usage)
        if url.startswith("https://r.jina.ai/"):
            target = url[len("https://r.jina.ai/"):]
            page = self.jina.get(target)
            if isinstance(page, int) or page is None:
                return Resp(page or 422, {"data": None, "code": page or 422, "name": "Error"})
            data = {"content": page, "usage": {"tokens": self.jina_tokens}}
            if target in self.jina_warning:
                data["warning"] = self.jina_warning[target]
            return Resp(200, {"code": 200, "data": data}, headers={"x-usage-tokens": str(self.jina_tokens)})
        if url == "https://api.firecrawl.dev/v2/team/credit-usage":
            return Resp(200, {"success": True, "data": {"remainingCredits": self.firecrawl_credits, "planCredits": 1000}})
        if url == "https://api.firecrawl.dev/v2/scrape":
            target = json.loads(kw["data"])["url"]
            page = self.firecrawl.get(target)
            if isinstance(page, int) or page is None:
                return Resp(page or 200, {"success": False, "error": "unavailable"})
            meta = {"statusCode": self.firecrawl_status.get(target, 200), "creditsUsed": 1}
            return Resp(200, {"success": True, "data": {"markdown": page, "metadata": meta}})
        raise AssertionError(f"unexpected HTTP {method} {url}")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "state" / "ledger.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    monkeypatch.delenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", raising=False)
    for k, v in KEYS.items():
        monkeypatch.setenv(k, v)
    from engine import contact_enrichment as ce
    from engine import free_lead_sourcing as fls
    fls.reset_run_state()
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy({}))        # independent of config/pilot_policy.yaml
    monkeypatch.setattr(ce, "_raw_budgets", lambda: {})
    monkeypatch.setattr(ce.ev, "millionverifier_cap", lambda: 50)
    web = FakeWeb()
    monkeypatch.setattr(fls, "_http", web)
    robots: list[str] = []
    monkeypatch.setattr(ce, "_robots_ok", lambda url: (robots.append(url), (url not in web.disallow, "test"))[1])
    verdicts: dict[str, str] = {}
    verified: list[str] = []
    monkeypatch.setattr(ce, "_verify", lambda e: (verified.append(e), verdicts.get(e, ce.FAIL_CLOSED))[1])
    yield SimpleNamespace(ce=ce, fls=fls, web=web, robots=robots, verdicts=verdicts, verified=verified, tmp=tmp_path,
                          ledger=tmp_path / "state" / "ledger.db")
    fls.reset_run_state()


def agent(env, **kw):
    args = {"brokerage": BROKERAGE, "office_domain": OFFICE, "city": "Testville", "state": "OH", "now": NOW}
    args.update(kw)
    return env.ce.find_agent_email(kw.pop("name", AGENT), **{k: v for k, v in args.items() if k != "name"})


def page(*lines: str) -> str:
    return "\n".join(lines) + "\n" + FILLER


# =============================================================================================================================
# where nothing is read from
# =============================================================================================================================
def test_the_deny_list_holds_every_people_search_site_portal_and_social_network_and_matches_only_those_domains(env):
    ce = env.ce
    must = {"truepeoplesearch.com", "fastpeoplesearch.com", "cyberbackgroundchecks.com", "whitepages.com", "spokeo.com", "beenverified.com",
            "radaris.com", "peoplefinders.com", "zillow.com", "redfin.com", "trulia.com", "realtor.com", "homes.com", "linkedin.com",
            "facebook.com", "instagram.com", "x.com", "twitter.com", "zoominfo.com", "rocketreach.co"}
    assert must <= ce.DENIED_DOMAINS
    assert ce.denied_host("www.zillow.com") and ce.denied_host("m.facebook.com") and ce.denied_host("someone@realtor.com")
    assert not ce.denied_host("notzillow.com") and not ce.denied_host(OFFICE) and not ce.denied_host("max.com")
    assert ce.url_problem("https://www.linkedin.com/in/quinn-sample") == "denied_domain"
    assert ce.url_problem("http://10.0.0.7/agents") == "raw_ip" and ce.url_problem("https://x.test/unsubscribe?u=1") == "action_link"
    assert ce.url_problem(PROFILE) is None
    assert set(ce.TAVILY_EXCLUDES) <= ce.DENIED_DOMAINS and len(ce.TAVILY_EXCLUDES) <= 150


def test_an_address_seen_only_on_a_denied_site_is_never_used_not_even_from_a_snippet(env):
    env.web.serper = organic(("https://www.zillow.com/profile/quinn-sample", "Quinn Sample - Realtor", "Email quinn.sample@gmail.com"),
                             ("https://www.linkedin.com/in/quinnsample", "Quinn Sample", "quinnsample@gmail.com (513) 555-0100"))
    env.web.finder = {"data": entry("qsample@samplecrest.test", source="https://www.zillow.com/profile/qsample")}
    out = agent(env, want_phone=False)
    assert env.verified == []                                     # nothing from Zillow / LinkedIn, Hunter's only source included
    assert out["email"] is None and out["phone"] is None and out["provenance"] is None
    env.web.serper = organic(("https://ohio-agents.test/directory", "Quinn Sample, Samplecrest Realty", "quinn.sample@gmail.com"))
    env.fls.reset_run_state()
    env.verdicts["quinn.sample@gmail.com"] = env.ce.SAFE
    out = agent(env, name="Quinn Q. Sample", want_phone=False, city="Otherville")
    assert out["email"] == "quinn.sample@gmail.com" and out["source"] == "serper" and out["evidence_url"] == "https://ohio-agents.test/directory"


# =============================================================================================================================
# whose address it is
# =============================================================================================================================
def test_only_the_agents_own_full_name_address_on_webmail_the_office_or_the_brokerage_domain_is_tried(env):
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty",
                              "quinn@gmail.com q.sample@othertown.test info@samplecrest.test listings.sample@samplecrest.test "
                              "robin.tester@samplecrest.test quinn.sample@samplecrest.test quinnsample@gmail.com"))
    out = agent(env, office_domain=None, want_phone=False)
    assert env.verified == ["quinnsample@gmail.com", "quinn.sample@samplecrest.test"]       # webmail first; the brokerage's own domain
    assert out["verdict"] == env.ce.FAIL_CLOSED and out["email"] == "quinnsample@gmail.com"
    ce = env.ce
    assert ce.person_email_problem("quinn@gmail.com", "quinn", "sample") == "not_their_name"
    assert ce.person_email_problem("q.sample@othertown.test", "quinn", "sample", brokerage=BROKERAGE) == "not_their_domain"
    assert ce.person_email_problem("info@samplecrest.test", "quinn", "sample", brokerage=BROKERAGE) == "role_or_relay"
    assert ce.person_email_problem("quinn.sample@zillow.com", "quinn", "sample") == "denied_domain"
    assert ce.person_email_problem("qsample@samplecrest.test", "quinn", "sample", office_domain=OFFICE) is None


def test_a_webmail_address_in_a_snippet_counts_only_when_that_result_names_the_brokerage_or_the_city(env):
    env.web.serper = organic(("https://ohio-agents.test/a", "Quinn Sample", "quinn.sample@gmail.com"),
                             ("https://ohio-agents.test/b", "Agents in Testville", "Quinn Sample quinnsample@gmail.com"))
    agent(env, want_phone=False, office_domain=None)
    assert env.verified == ["quinnsample@gmail.com"]                     # the first result names neither: a namesake's address, maybe
    ce = env.ce
    assert ce.corroborated("Quinn Sample, Samplecrest Realty", BROKERAGE, None) and ce.corroborated("anything", None, None)
    assert not ce.corroborated("Quinn Sample realty group", "Samplecrest Realty Group", "Testville")


def test_a_brokerage_portals_own_agent_address_needs_evidence_on_an_allowed_page_and_its_pages_are_never_read(env):
    ce = env.ce
    assert not ce.denied_address_domain("redfin.com") and ce.denied_address_domain("zillow.com") and ce.denied_host("redfin.com")
    assert ce.domain_param("redfin.com") == "redfin.com" and ce.domain_param("zillow.com") == "" and ce.domain_param("gmail.com") == ""
    assert ce.domain_param("https://www.Samplecrest.test/agents") == OFFICE and ce.domain_param("intranet.local") == ""
    profile = "https://www.redfin.com/real-estate-agents/quinn-sample"
    env.web.finder = {"data": entry("quinn.sample@redfin.com", source=profile)}
    env.web.serper = organic((profile, "Quinn Sample | Redfin Agent", "quinn.sample@redfin.com 513-555-0100"))
    out = agent(env, brokerage="Redfin", office_domain="redfin.com")
    assert env.verified == [] and out["email"] is None and env.robots == [] and env.web.hits("r.jina.ai") == []
    assert env.web.hits("email-finder")[0][2]["params"]["domain"] == "redfin.com"
    env.fls.reset_run_state()
    env.web.finder = {"data": entry("quinn.sample@redfin.com", source="https://ohio-agents.test/roster")}
    env.verdicts["quinn.sample@redfin.com"] = ce.SAFE
    out = agent(env, brokerage="Redfin", office_domain="redfin.com", now=NOW + timedelta(days=31), want_phone=False)
    assert (out["email"], out["evidence_url"]) == ("quinn.sample@redfin.com", "https://ohio-agents.test/roster")


def test_the_page_fetcher_itself_refuses_a_denied_or_private_url(env):
    ce = env.ce
    run = ce._Run(NOW, False, ce.provider_caps())
    for url in ("https://www.zillow.com/profile/quinn-sample", "http://192.168.1.5/agents", "https://intranet.local/x"):
        assert ce._page(run, url) is None
    assert env.web.calls == [] and env.robots == [] and "page_not_allowed" in run.reasons


def test_the_agents_own_site_counts_only_when_its_page_names_the_brokerage(env):
    own = "https://quinnsamplehomes.test/about"
    env.web.serper = organic((own, "Quinn Sample Homes", "Your local agent"))
    env.web.jina[own] = page("Quinn Sample", "Write to quinn.sample@quinnsamplehomes.test", "Independent agent since 2019.")
    out = agent(env, office_domain=None, want_phone=False)
    assert env.verified == [] and out["email"] is None            # the page doesn't name the current brokerage
    env.fls.reset_run_state()
    env.web.jina[own] = page("Quinn Sample, REALTOR with Samplecrest Realty", "Write to quinn.sample@quinnsamplehomes.test")
    env.web.calls.clear()
    out = agent(env, office_domain=None, want_phone=False, now=NOW + timedelta(days=31))
    assert env.verified == ["quinn.sample@quinnsamplehomes.test"] and out["source"] == "jina" and out["evidence_url"] == own


def test_a_company_address_is_on_its_own_domain_and_webmail_only_when_its_own_site_prints_it(env):
    ce = env.ce
    assert ce.company_email_problem("deals@silvermoorcapital.test", company_domain="silvermoorcapital.test") is None
    assert ce.company_email_problem("info@silvermoorcapital.test", company_domain="silvermoorcapital.test") == "role_or_relay"
    assert ce.company_email_problem("silvermoor.deals@gmail.com", company_domain="silvermoorcapital.test") == "not_the_company"
    assert ce.company_email_problem("silvermoor.deals@gmail.com", company_domain="silvermoorcapital.test", on_company_site=True) is None
    assert ce.company_email_problem("deals@othercapital.test", company_domain="silvermoorcapital.test") == "not_the_company"
    site = "https://www.silvermoorcapital.test/contact"
    env.web.serper = organic(("https://dayton-investors.test/list", "Dayton cash buyers", "Silvermoor Capital silvermoor.deals@gmail.com"),
                             (site, "Contact | Silvermoor Capital Partners", "We buy houses in Dayton"))
    env.web.jina[site] = page("Silvermoor Capital Partners", "Email silvermoor.deals@gmail.com or call (937) 555-0140")
    env.verdicts["silvermoor.deals@gmail.com"] = ce.SAFE
    out = ce.find_company_contact("Silvermoor Capital Partners LLC", domain="silvermoorcapital.test", city="Dayton", state="OH", now=NOW)
    assert out["email"] == "silvermoor.deals@gmail.com" and out["source"] == "jina" and out["evidence_url"] == site
    assert out["phone"] == "9375550140" and out["phone_evidence_url"] == site


def test_a_person_s_name_is_not_looked_up_as_a_company(env):
    out = env.ce.find_company_contact("Quinn Sample", city="Dayton", state="OH", now=NOW)
    assert out["email"] is None and "not_an_organization" in out["reasons"] and env.web.calls == []
    assert env.ce.looks_like_organization("Silvermoor Capital Partners LLC") and not env.ce.looks_like_organization("Quinn Sample")


def test_a_company_s_own_site_is_found_by_its_host_and_title_and_place_never_by_a_lookalike(env):
    ce = env.ce
    golf = ("https://silvermoor.test/", "Silvermoor Golf Club", "Tee times in Dayton")
    news = ("https://news.test/silvermoor", "Silvermoor Capital Partners buys 3 houses", "Dayton, Ohio")
    other_city = ("https://silvermoorcapital.test/", "Silvermoor Capital Partners", "Office in Phoenix, Arizona")
    real = ("https://www.silvermoorcapitalpartners.test/", "Silvermoor Capital Partners | We Buy Houses", "Cash offers in Dayton, OH")
    assert ce.discover_company_domain([golf, news, other_city, real], "Silvermoor Capital Partners LLC", city="Dayton", state="OH") \
        == ("silvermoorcapitalpartners.test", real[0])
    assert ce.discover_company_domain([real], "Capital Partners LLC") is None          # generic words only: could be anyone
    env.web.serper = organic(golf, real)
    env.web.domain_search["silvermoorcapitalpartners.test"] = {"data": {"accept_all": False, "emails": [
        entry("info@silvermoorcapitalpartners.test", kind="generic", source=real[0]),
        entry("offers@silvermoorcapitalpartners.test", kind="generic", source=real[0])]}}
    env.verdicts["offers@silvermoorcapitalpartners.test"] = ce.SAFE
    out = ce.find_company_contact("Silvermoor Capital Partners LLC", city="Dayton", state="OH", now=NOW, want_phone=False)
    assert out["email"] == "offers@silvermoorcapitalpartners.test" and out["source"] == "hunter" and "domain_discovered" in out["reasons"]
    assert env.verified == ["offers@silvermoorcapitalpartners.test"]                     # the role inbox is never tried


def test_an_llc_named_like_a_person_is_searched_and_recognized_only_in_its_recorded_legal_form(env):
    ce = env.ce
    assert ce.name_shaped("QUINN SAMPLE LLC") and ce.name_shaped("Quinn Q. Sample, L.L.C.") and ce.name_shaped("QUINN AND SAMPLE LLC")
    assert not any(ce.name_shaped(n) for n in ("Silvermoor Capital Partners LLC", "SILVERMOOR LLC", "Quinn Sample Homes LLC", "Sample 21 LLC"))
    namesake = ("https://www.quinnsamplerealty.test/contact", "Quinn Sample Realty | Columbus Ohio", "Call Quinn, your Columbus agent")
    own = ("https://quinnsamplellc.test/", "Quinn Sample LLC | We Buy Houses", "Cash offers in Columbus, OH")
    assert ce.discover_company_domain([namesake], "QUINN SAMPLE LLC", city="Columbus", state="OH") is None
    assert ce.discover_company_domain([namesake, own], "QUINN SAMPLE, L.L.C.", city="Columbus", state="OH") == ("quinnsamplellc.test", own[0])
    assert ce.formal_name_in("Quinn & Sample, L.L.C. - Home", "THE QUINN AND SAMPLE LLC")
    assert not ce.formal_name_in("Quinn Sample Realty", "QUINN SAMPLE LLC") and not ce.formal_name_in("Quinn Sample LLCs", "QUINN SAMPLE LLC")
    env.web.serper = organic(namesake)
    env.web.domain_search["quinnsamplerealty.test"] = {"data": {"accept_all": False, "emails": [
        entry("quinn@quinnsamplerealty.test", source=namesake[0])]}}
    env.verdicts["quinn@quinnsamplerealty.test"] = ce.SAFE
    out = ce.find_company_contact("QUINN SAMPLE LLC", city="Columbus", state="OH", now=NOW)
    assert out["email"] is None and env.verified == [] and env.web.hits("domain-search") == [] and env.robots == []
    assert "personal_name_entity" in out["reasons"]                                       # the namesake realtor is never written to
    q = json.loads(env.web.hits("serper")[0][2]["data"])["q"]
    assert q.startswith('"Quinn Sample LLC" Columbus OH email')                           # the company as recorded, never the bare name
    out = ce.find_company_contact("QUINN SAMPLE LLC", domain="quinnsamplellc.test", city="Columbus", state="OH", now=NOW, want_phone=False)
    assert env.web.hits("domain-search")[-1][2]["params"]["domain"] == "quinnsamplellc.test"        # a domain on record is the link


# =============================================================================================================================
# the waterfall
# =============================================================================================================================
def test_a_safe_hunter_address_seen_on_a_public_page_ends_the_search(env):
    env.web.finder = {"data": entry("qsample@samplecrest.test")}
    env.verdicts["qsample@samplecrest.test"] = env.ce.SAFE
    out = agent(env, phone="(513) 555-0199")
    assert (out["email"], out["verdict"], out["source"], out["evidence_url"]) == ("qsample@samplecrest.test", env.ce.SAFE, "hunter", PROFILE)
    assert out["spent"] == {"hunter": 1} and out["checked"] == 1 and out["provenance"] == "found"
    assert env.web.hits("serper") == [] and env.web.hits("jina") == [] and env.fls.used("hunter", NOW) == 1
    finder = env.web.hits("email-finder")[0][2]["params"]
    assert finder == {"first_name": "quinn", "last_name": "sample", "domain": OFFICE}


def test_hunter_guesses_low_scores_and_sourceless_hits_are_never_used(env):
    for bad in (entry("qsample@samplecrest.test", provenance="inferred"), entry("qsample@samplecrest.test", score=60),
                entry("qsample@samplecrest.test", source=None)):
        env.fls.reset_run_state()
        env.web.finder = {"data": bad}
        env.web.domain_search[OFFICE] = {"data": {"accept_all": False, "emails": [bad]}}
        out = agent(env, want_phone=False, now=NOW + timedelta(days=40 * (len(env.web.calls) + 1)))
        assert env.verified == [] and out["email"] is None


def test_a_catch_all_answer_is_returned_as_such_and_its_domain_costs_no_second_verification(env):
    env.web.finder = {"data": entry("qsample@samplecrest.test")}
    env.verdicts["qsample@samplecrest.test"] = env.ce.CATCH_ALL
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample", "quinn.sample@samplecrest.test"))
    out = agent(env, want_phone=False)
    assert env.verified == ["qsample@samplecrest.test"]                                   # the second samplecrest address is not verified
    assert (out["email"], out["verdict"]) == ("qsample@samplecrest.test", env.ce.CATCH_ALL) and "catch_all_domain" in out["reasons"]
    env.fls.reset_run_state()
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample", "quinn.sample@samplecrest.test quinn.sample@gmail.com"))
    env.verdicts["quinn.sample@gmail.com"] = env.ce.SAFE
    out = agent(env, want_phone=False, now=NOW + timedelta(days=31))
    assert (out["email"], out["verdict"]) == ("quinn.sample@gmail.com", env.ce.SAFE)
    assert env.verified.count("quinn.sample@samplecrest.test") == 0


def test_hunter_accept_all_and_a_cached_catch_all_verdict_spend_no_verifier_credit(env):
    env.web.finder = {"data": {**entry("qsample@samplecrest.test"), "accept_all": True}}
    out = agent(env, want_phone=False)
    assert env.verified == [] and out["verdict"] == env.ce.CATCH_ALL
    con = sqlite3.connect(env.tmp / "verify.db")
    con.execute("CREATE TABLE verified (email TEXT PRIMARY KEY, verdict TEXT, provider TEXT, checked_at REAL)")
    con.execute("INSERT INTO verified VALUES (?,?,?,?)", ("someone@brightpath.test", env.ce.CATCH_ALL, "emailable", time.time()))
    con.commit()
    con.close()
    env.fls.reset_run_state()
    env.web.calls.clear()
    out = agent(env, office_domain="brightpath.test", brokerage="Brightpath Homes", want_phone=False)
    assert env.web.hits("hunter.io") == [] and env.verified == []                        # a catch-all office domain: Hunter can't help


def test_exclude_skips_a_known_catch_all_domain_and_an_invalid_address(env):
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample",
                              "qsample@samplecrest.test quinn.sample@gmail.com quinnsample@gmail.com"))
    out = agent(env, exclude=["samplecrest.test", "Quinn.Sample@gmail.com"], want_phone=False)
    assert env.web.hits("hunter.io") == [] and env.verified == ["quinnsample@gmail.com"] and "excluded" in out["reasons"]


def test_no_hunter_credit_buys_an_address_on_the_brokerage_domain_the_caller_excluded(env):
    # No office e-mail on the listing: the finder would search by the brokerage's NAME, which Hunter resolves to the brokerage's own
    # domain, the catch-all domain the caller just excluded. Whatever it found there could only be dropped.
    env.web.finder = {"data": entry("quinn.sample@samplecrest.test")}
    env.verdicts["quinn.sample@samplecrest.test"] = env.ce.SAFE
    out = agent(env, office_domain=None, exclude=["samplecrest.test"], want_phone=False)
    assert env.web.hits("hunter.io") == [] and "hunter" not in out["spent"] and out["email"] is None
    assert "brokerage_domain_excluded" in out["reasons"] and env.fls.used("hunter", NOW) == 0
    # another firm's excluded domain (a company-wide stop) says nothing about this brokerage's: the finder still runs by its name
    env.fls.reset_run_state()
    env.web.calls.clear()
    out = agent(env, office_domain=None, exclude=["otherfirm.test"], want_phone=False, now=NOW + timedelta(days=31))
    assert env.web.hits("email-finder")[0][2]["params"] == {"first_name": "quinn", "last_name": "sample", "company": BROKERAGE}
    assert (out["email"], out["verdict"], out["source"]) == ("quinn.sample@samplecrest.test", env.ce.SAFE, "hunter")


def test_tavily_runs_only_when_serper_has_nothing_and_never_for_a_company_unless_switched_on(env, monkeypatch):
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty", "quinn.sample@gmail.com"))
    agent(env, want_phone=False)
    assert env.web.hits("tavily") == []
    monkeypatch.delenv("SERPER_API_KEY")
    env.web.tavily = {"results": [{"url": "https://ohio-agents.test/t", "title": "Quinn Sample",
                                   "content": "Quinn Sample of Samplecrest Realty, quinnsample@gmail.com"}]}
    env.verdicts["quinnsample@gmail.com"] = env.ce.SAFE
    out = agent(env, want_phone=False, city="Otherville")
    assert out["source"] == "tavily" and out["email"] == "quinnsample@gmail.com"
    body = json.loads(env.web.hits("api.tavily.com/search")[0][2]["data"])
    assert body["search_depth"] == "basic" and "zillow.com" in body["exclude_domains"] and "-site:" not in body["query"]
    env.web.calls.clear()
    env.ce.find_company_contact("Silvermoor Capital Partners LLC", city="Dayton", state="OH", now=NOW)
    assert env.web.hits("tavily") == []
    monkeypatch.setenv("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "on")
    env.ce.find_company_contact("Silvermoor Capital Partners LLC", city="Dayton", state="OH", now=NOW)
    assert len(env.web.hits("api.tavily.com/search")) == 1


def test_the_serper_query_names_the_agent_and_excludes_the_portals(env):
    agent(env, want_phone=False, office_domain=None)
    q = json.loads(env.web.hits("serper")[0][2]["data"])["q"]
    assert q.startswith('"Quinn Sample" Samplecrest Realty Testville OH email') and "-site:zillow.com" in q and "-site:linkedin.com" in q


# =============================================================================================================================
# pages: robots first, then Jina, else Firecrawl; at most two
# =============================================================================================================================
def test_pages_are_robots_checked_before_any_fetch_fall_back_to_firecrawl_and_stop_at_two(env):
    urls = [f"https://www.samplecrest.test/agents/quinn-sample-{i}" for i in range(4)]
    env.web.serper = organic(*[(u, "Quinn Sample | Samplecrest Realty", "Agent profile") for u in urls],
                             ("https://news.test/quinn-sample", "Quinn Sample wins award", "Local news"))
    env.web.disallow.add(urls[0])
    env.web.jina[urls[1]] = 500
    env.web.firecrawl[urls[1]] = page("Quinn Sample", "no address here")
    env.web.jina[urls[2]] = page("Quinn Sample", "still none")
    out = agent(env)
    assert env.robots == urls[:3]                                      # the TARGET page is checked, never the fetcher's own address
    fetched = [c[1] for c in env.web.calls if "r.jina.ai" in c[1]] + [json.loads(c[2]["data"])["url"] for c in env.web.hits("v2/scrape")]
    assert urls[0] not in " ".join(fetched) and urls[3] not in " ".join(fetched) and "news.test" not in " ".join(fetched)
    assert len(env.web.hits("v2/scrape")) == 1 and len(env.web.hits("r.jina.ai")) == 2
    assert {"robots_refused"} <= set(out["reasons"]) and out["spent"]["firecrawl"] == 1


def test_firecrawl_gets_only_its_basic_proxy_and_a_site_that_refuses_a_reader_is_left_alone_for_a_week(env):
    team = "https://www.samplecrest.test/agents/quinn-sample-team"
    env.web.serper = organic((PROFILE, "Quinn Sample | Samplecrest Realty", "Agent profile"), (team, "Quinn Sample | Samplecrest Realty", "Team"))
    env.web.jina[PROFILE] = 500                                         # Jina itself failed: the page goes to Firecrawl ...
    env.web.firecrawl[PROFILE] = page("Access denied", "quinn.sample@samplecrest.test")
    env.web.firecrawl_status[PROFILE] = 403                             # ... whose basic proxy the site refuses
    env.web.jina[team] = page("Quinn Sample", "quinn.sample@samplecrest.test", "Cell 513-555-0100")
    env.verdicts["quinn.sample@samplecrest.test"] = env.ce.SAFE
    out = agent(env)
    assert [json.loads(c[2]["data"])["proxy"] for c in env.web.hits("v2/scrape")] == ["basic"]     # never Firecrawl's anti-bot proxies
    assert "page_blocked" in out["reasons"] and env.verified == [] and out["email"] is None and out["phone"] is None
    assert env.robots == [PROFILE] and len(env.web.hits("r.jina.ai")) == 1                         # the rest of that site: not asked
    env.fls.reset_run_state()
    env.web.calls.clear()
    env.robots.clear()
    robin = "https://www.samplecrest.test/agents/robin-tester"
    env.web.serper = organic((robin, "Robin Tester | Samplecrest Realty", "Agent profile"))
    env.web.jina[robin] = page("Robin Tester", "Cell 513-555-0160")
    out = agent(env, name="Robin Tester", now=NOW + timedelta(days=6))                             # another lookup, the same site
    assert "page_blocked" in out["reasons"] and env.robots == [] and not env.web.hits("r.jina.ai") and not env.web.hits("v2/scrape")
    assert "jina" not in out["spent"] and "firecrawl" not in out["spent"]
    out = agent(env, name="Robin Tester", now=NOW + timedelta(days=8))
    assert out["phone"] == "5135550160" and env.robots == [robin]                                  # remembered a week, not for ever


def test_a_page_the_site_answers_with_an_error_is_never_read_nor_handed_to_the_other_reader(env):
    ce = env.ce
    env.web.serper = organic((PROFILE, "Quinn Sample | Samplecrest Realty", "Agent profile"))
    env.web.jina[PROFILE] = page("Attention Required", "quinn.sample@samplecrest.test")     # the block page Jina read for us
    env.web.jina_warning[PROFILE] = "Target URL returned error 403: Forbidden"
    env.web.firecrawl[PROFILE] = page("Quinn Sample", "quinn.sample@samplecrest.test")
    env.verdicts["quinn.sample@samplecrest.test"] = ce.SAFE
    out = agent(env, want_phone=False)
    assert env.web.hits("v2/scrape") == [] and env.verified == [] and out["email"] is None and "page_blocked" in out["reasons"]
    gone = "https://quinnsamplehomes.test/about"                        # the agent's own site: a page that is simply gone
    env.fls.reset_run_state()
    env.web.serper = organic((gone, "Quinn Sample Homes", "Your local agent"))
    env.web.jina[gone] = page("Not Found")
    env.web.jina_warning[gone] = "Target URL returned error 404: Not Found"
    env.web.firecrawl[gone] = page("Quinn Sample", "Cell 513-555-0100")
    out = agent(env, office_domain=None, now=NOW + timedelta(days=31))
    assert env.web.hits("v2/scrape") == [] and "page_error" in out["reasons"] and "page_blocked" not in out["reasons"]
    assert (ce._target_status(403), ce._target_status("429"), ce._target_status("Target URL returned error 451: x")) == (403, 429, 451)
    assert ce._target_status("This page may not be fully loaded") is None and ce._target_status(True) is None


def test_phones_come_only_from_fetched_pages_near_the_name_and_never_a_fax_toll_free_or_office_line(env):
    env.web.serper = organic((PROFILE, "Quinn Sample - Samplecrest Realty", "Quinn Sample (513) 555-0177"))
    env.web.jina[PROFILE] = page("Quinn Sample", "Office: (513) 555-0102", "Fax: (513) 555-0101", "Toll free 800-555-0103",
                                 "Cell: 513.555.0100", "x" * 400, "Front desk 513-555-0104")
    out = agent(env)
    assert out["phone"] == "5135550100" and out["phone_source"] == "jina" and out["phone_evidence_url"] == PROFILE
    env.fls.reset_run_state()
    env.web.jina[PROFILE] = page("Quinn Sample", "Fax: (513) 555-0101 | 513-555-0108 (fax)")
    out = agent(env, now=NOW + timedelta(days=31))
    assert out["phone"] is None                                        # the snippet's number is never taken either
    ce = env.ce
    text = "Silvermoor Capital Partners\nMain office: (937) 555-0150\n"
    assert ce.phones_near(text, ce._anchors(text, [ce._company_anchor(["silvermoor", "capital", "partners"])]), person=False)[0][2] == "9375550150"
    assert ce.phones_near(text, ce._anchors(text, [ce._company_anchor(["silvermoor", "capital", "partners"])]), person=True) == []
    line = "Phone: 513-555-0110 Fax: 513-555-0111 Quinn Sample"
    assert [p[2] for p in ce.phones_near(line, ce._anchors(line, [ce._person_anchor("quinn", "sample")]), person=True)] == ["5135550110"]
    for far_or_free in ("Quinn Sample " + "x" * 400 + " Cell 513-555-0105", "Quinn Sample 1-800-555-0109", "Quinn Sample (513) 555-0112 (fax)"):
        assert ce.phones_near(far_or_free, ce._anchors(far_or_free, [ce._person_anchor("quinn", "sample")]), person=True) == []


def test_a_known_listing_phone_skips_the_phone_hunt_and_anchors_a_page_without_the_full_name(env):
    env.web.finder = {"data": entry("qsample@samplecrest.test")}
    env.verdicts["qsample@samplecrest.test"] = env.ce.SAFE
    out = agent(env, phone="513-555-0199")
    assert out["phone"] is None and env.web.hits("serper") == []
    ce = env.ce
    text = "Q. Sample\nDirect 513-555-0199\nCell: 513-555-0198\n"
    assert [p[2] for p in ce.phones_near(text, ce._anchors(text, [ce._person_anchor("quinn", "sample")], "5135550199"), person=True)] \
        == ["5135550199", "5135550198"]                                  # nearest the known number first
    assert ce.phones_near(text, ce._anchors(text, [ce._person_anchor("quinn", "sample")]), person=True) == []


# =============================================================================================================================
# money: budgets claimed first, provider balances, caches, dry runs
# =============================================================================================================================
def test_every_paid_call_is_claimed_first_and_a_spent_budget_stops_it(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy({"budgets": {"hunter_searches_month": 1, "serper_queries_month": 1}}))
    monkeypatch.delenv("TAVILY_API_KEY")                                    # a failed Serper call would hand over to Tavily
    env.web.serper = requests.ConnectionError("down")
    out = agent(env, want_phone=False)
    assert fls.used("serper", NOW) == 1 and fls.used("hunter", NOW) == 1 and out["spent"] == {"hunter": 1, "serper": 1}
    env.web.calls.clear()
    out = agent(env, name="Robin Tester", want_phone=False)
    assert env.web.hits("email-finder") == [] and env.web.hits("serper") == []
    assert {"hunter_cap", "serper_cap"} <= set(out["reasons"]) and out["spent"] == {}
    assert fls.used("serper", NOW) == 1 and fls.used("hunter", NOW) == 1


def test_the_providers_own_balance_stops_a_call_and_is_reused_for_an_hour(env):
    env.web.hunter_credits = 0
    out = agent(env, want_phone=False)
    assert env.web.hits("email-finder") == [] and "hunter_no_credits" in out["reasons"] and len(env.web.hits("/account")) == 1
    agent(env, name="Robin Tester", want_phone=False, now=NOW + timedelta(minutes=30))
    assert len(env.web.hits("/account")) == 1                          # the balance answer is reused inside the hour
    env.web.hunter_credits = 30
    agent(env, name="Robin Tester", want_phone=False, now=NOW + timedelta(minutes=61))
    assert len(env.web.hits("/account")) == 2 and len(env.web.hits("email-finder")) == 1
    env.web.firecrawl_credits = 3                                       # under the reserve kept for engine/ceo_research_tools.py
    env.web.serper = organic((PROFILE, "Quinn Sample", "profile"))
    env.web.jina[PROFILE] = 500
    out = agent(env, now=NOW + timedelta(days=31))
    assert env.web.hits("v2/scrape") == [] and "firecrawl_no_credits" in out["reasons"]


def test_tavily_s_balance_counts_the_plan_never_pay_as_you_go(env):
    ce = env.ce
    assert ce._tavily_remaining({"key": {"usage": 10, "limit": 1000}, "account": {"plan_usage": 998, "plan_limit": 1000}}) == 2
    assert ce._tavily_remaining({"key": {"usage": 5, "limit": None}, "account": {"plan_usage": 1004, "plan_limit": 1000,
                                                                                   "paygo_usage": 4, "paygo_limit": 100}}) == -4
    assert ce._tavily_remaining({}) is None


def test_every_answer_is_cached_thirty_days(env):
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty", "quinn.sample@gmail.com"))
    agent(env, want_phone=False)
    agent(env, want_phone=False, now=NOW + timedelta(days=29))
    assert len(env.web.hits("serper")) == 1 and len(env.web.hits("email-finder")) == 1
    agent(env, want_phone=False, now=NOW + timedelta(days=31))
    assert len(env.web.hits("serper")) == 2


def test_a_dry_run_makes_no_call_no_claim_and_no_write_and_reads_only_the_caches(env):
    out = agent(env, dry=True)
    assert env.web.calls == [] and env.verified == [] and not env.ledger.exists() and out["spent"] == {}
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty", "quinn.sample@gmail.com"))
    agent(env, want_phone=False)                                          # a live run fills the ledger's cache
    con = sqlite3.connect(env.tmp / "verify.db")
    con.execute("CREATE TABLE IF NOT EXISTS verified (email TEXT PRIMARY KEY, verdict TEXT, provider TEXT, checked_at REAL)")
    con.execute("INSERT OR REPLACE INTO verified VALUES (?,?,?,?)", ("quinn.sample@gmail.com", env.ce.SAFE, "emailable", time.time()))
    con.commit()
    con.close()
    env.web.calls.clear()
    env.verified.clear()
    before = (env.ledger.stat().st_mtime_ns, env.fls.used("serper", NOW), env.fls.used("hunter", NOW))
    out = agent(env, dry=True, want_phone=False)
    assert env.web.calls == [] and env.verified == [] and (out["email"], out["verdict"]) == ("quinn.sample@gmail.com", env.ce.SAFE)
    assert (env.ledger.stat().st_mtime_ns, env.fls.used("serper", NOW), env.fls.used("hunter", NOW)) == before


def test_no_key_ever_reaches_the_answer_the_cache_or_the_console(env, capsys):
    env.web.serper = organic((PROFILE, "Quinn Sample | Samplecrest Realty", "profile"))
    env.web.jina[PROFILE] = 500
    env.web.firecrawl[PROFILE] = page("Quinn Sample", "quinn.sample@samplecrest.test", "Cell 513-555-0100")
    out = agent(env)
    status = env.ce.budget_status(NOW)
    dumped = json.dumps([out, status]) + capsys.readouterr().out + capsys.readouterr().err
    con = sqlite3.connect(env.ledger)
    dumped += json.dumps(con.execute("SELECT * FROM cache").fetchall() + con.execute("SELECT * FROM usage").fetchall())
    con.close()
    assert out["phone"] == "5135550100" and {"hunter", "serper", "jina", "firecrawl"} <= set(out["spent"])
    for key in KEYS.values():
        assert key not in dumped
    for method, url, kw in env.web.calls:                                   # keys travel in headers, never in a URL or a body
        assert not any(k in url or k in json.dumps(kw.get("params") or {}) or k in str(kw.get("data") or "") for k in KEYS.values())


def test_a_refusing_provider_is_not_asked_again_in_the_process(env):
    env.web.serper = 429
    out = agent(env, want_phone=False)
    assert "serper_stopped" in out["reasons"]
    agent(env, name="Robin Tester", want_phone=False)
    assert len(env.web.hits("serper")) == 1


def test_jina_tokens_are_metered_and_its_token_cap_hands_the_page_to_firecrawl(env, monkeypatch):
    monkeypatch.setattr(env.ce, "_raw_budgets", lambda: {"jina_tokens_month": 1500})
    env.web.jina_tokens = 1600
    env.web.serper = organic((PROFILE, "Quinn Sample", "profile"))
    env.web.jina[PROFILE] = page("Quinn Sample", "nothing")
    out = agent(env)
    assert out["spent"]["jina_tokens"] == 1600 and env.ce._meter("jina_tokens", NOW) == 1600
    other = "https://www.samplecrest.test/agents/robin-tester"
    env.web.serper = organic((other, "Robin Tester", "profile"))
    env.web.jina[other] = page("Robin Tester", "Cell 513-555-0160")
    env.web.firecrawl[other] = page("Robin Tester", "Cell 513-555-0160")
    out = agent(env, name="Robin Tester")
    assert "jina_token_cap" in out["reasons"] and out["phone"] == "5135550160" and out["phone_source"] == "firecrawl"
    assert not any(other in c[1] for c in env.web.hits("r.jina.ai"))


def test_the_policy_budgets_are_read_under_any_reasonable_name_and_held_to_the_hard_caps(env, monkeypatch):
    ce = env.ce
    monkeypatch.setattr(ce, "_raw_budgets", lambda: {})
    caps = ce.provider_caps()
    assert (caps["tavily"], caps["jina"], caps["firecrawl"], caps["jina_tokens"]) == (200, 300, 200, 2_000_000)
    assert (caps["hunter"], caps["serper"]) == (45, 300)
    monkeypatch.setattr(ce, "_raw_budgets", lambda: {"tavily": {"monthly": 40}, "jina_calls_month": 5000, "firecrawl_credits_month": 120,
                                                     "jina_tokens_month": 3_000_000, "rentcast_arv_calls_month": 9})
    caps = ce.provider_caps()
    assert (caps["tavily"], caps["jina"], caps["firecrawl"], caps["jina_tokens"]) == (40, 2_000, 120, 3_000_000)


def test_budget_status_reports_use_caps_and_cached_balances_without_a_call_unless_live(env, monkeypatch):
    env.web.finder = {"data": entry("qsample@samplecrest.test")}
    env.verdicts["qsample@samplecrest.test"] = env.ce.SAFE
    agent(env, want_phone=False)
    env.web.calls.clear()
    st = env.ce.budget_status(NOW + timedelta(minutes=5))
    assert env.web.calls == []
    assert st["hunter"] == {"used": 1, "cap": 45, "remaining": 39.0} and st["serper"]["remaining"] is None
    assert st["tavily"]["remaining"] is None and st["jina"]["tokens_used"] == 0
    assert st["millionverifier"] == {"remaining": None, "used": 0, "cap": 50} and st["emailable"] == {"remaining": None}
    monkeypatch.setattr(env.ce.ev, "remaining_credits", lambda p: {"emailable": 131.0, "millionverifier": 0.0}[p])
    st = env.ce.budget_status(NOW + timedelta(hours=2), live=True)
    assert st["tavily"]["remaining"] == 990 and st["firecrawl"]["remaining"] == 900 and st["hunter"]["remaining"] == 40
    assert st["emailable"] == {"remaining": 131.0} and st["millionverifier"] == {"remaining": 0.0, "used": 0, "cap": 50}


# =============================================================================================================================
# limits of one lookup
# =============================================================================================================================
def test_at_most_three_verifications_per_lookup(env):
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample in Testville",
                              "quinn.sample@gmail.com quinnsample@gmail.com qsample@gmail.com sample.quinn@gmail.com samplequinn@gmail.com"))
    out = agent(env, want_phone=False)
    assert len(env.verified) == 3 and "verify_cap" in out["reasons"] and out["verdict"] == env.ce.FAIL_CLOSED


def test_the_last_verification_waits_for_the_agents_own_page_the_best_evidence(env):
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty",
                              "quinnsample@gmail.com quinn.sample@gmail.com qsample@gmail.com"),
                             (PROFILE, "Quinn Sample | Samplecrest Realty", "Agent profile"))
    env.web.jina[PROFILE] = page("Quinn Sample", "Email quinn.sample@samplecrest.test")
    env.verdicts["quinn.sample@samplecrest.test"] = env.ce.SAFE
    out = agent(env, want_phone=False)
    assert (out["email"], out["verdict"], out["source"], out["evidence_url"]) == ("quinn.sample@samplecrest.test", env.ce.SAFE, "jina", PROFILE)
    assert env.verified == ["quinnsample@gmail.com", "quinn.sample@gmail.com", "quinn.sample@samplecrest.test"]   # the third snippet: never
    # the page held nothing new: the candidate that waited gets the verification after all
    env.fls.reset_run_state()
    env.verified.clear()
    env.web.jina[PROFILE] = page("Quinn Sample", "Call the front desk")
    out = agent(env, want_phone=False, now=NOW + timedelta(days=31))
    assert env.verified == ["quinnsample@gmail.com", "quinn.sample@gmail.com", "qsample@gmail.com"] and len(env.web.hits("r.jina.ai")) == 2
    assert out["verdict"] == env.ce.FAIL_CLOSED and "verify_cap" not in out["reasons"]
    # with no page to read, nothing waits: the same three, in the order they came, and the cap after them
    env.fls.reset_run_state()
    env.verified.clear()
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty",
                              "quinnsample@gmail.com quinn.sample@gmail.com qsample@gmail.com samplequinn@gmail.com"))
    out = agent(env, want_phone=False, now=NOW + timedelta(days=62))
    assert env.verified == ["quinnsample@gmail.com", "quinn.sample@gmail.com", "qsample@gmail.com"] and "verify_cap" in out["reasons"]


def test_no_page_is_bought_once_no_verification_is_left_unless_a_phone_is_wanted(env):
    # Hunter's own hits use up the three verifications: whatever a page printed could not be verified now, so no page is bought for an
    # e-mail alone (no robots check, no Jina / Firecrawl claim) ...
    env.web.domain_search[OFFICE] = {"data": {"accept_all": False, "emails": [
        entry(f"{local}@samplecrest.test") for local in ("quinn.sample", "qsample", "quinnsample")]}}
    env.web.serper = organic((PROFILE, "Quinn Sample | Samplecrest Realty", "Agent profile"))
    env.web.jina[PROFILE] = page("Quinn Sample", "Email sample.quinn@samplecrest.test", "Cell: 513-555-0100")
    env.verdicts["sample.quinn@samplecrest.test"] = env.ce.SAFE
    out = agent(env, want_phone=False)
    assert len(env.verified) == 3 and env.robots == [] and env.web.hits("r.jina.ai") == [] and env.web.hits("v2/scrape") == []
    assert "jina" not in out["spent"] and "firecrawl" not in out["spent"] and "verify_cap" in out["reasons"] and env.fls.used("jina", NOW) == 0
    # ... while a lookup that wants the phone still reads the page for it
    env.fls.reset_run_state()
    out = agent(env, now=NOW + timedelta(days=31))
    assert env.robots == [PROFILE] and out["phone"] == "5135550100" and out["verdict"] == env.ce.FAIL_CLOSED
    # the same for a company: Hunter's three hits on its domain leave nothing a page could verify
    env.fls.reset_run_state()
    env.robots.clear()
    env.web.calls.clear()
    d = "silvermoorcapital.test"
    env.web.domain_search[d] = {"data": {"accept_all": False, "emails": [
        entry(f"{local}@{d}", source=f"https://www.{d}/team") for local in ("quinn", "robin", "casey")]}}
    env.web.jina[f"https://{d}/"] = page("Silvermoor Capital Partners", f"deals@{d}")
    out = env.ce.find_company_contact("Silvermoor Capital Partners LLC", domain=d, city="Dayton", state="OH", now=NOW, want_phone=False)
    assert env.robots == [] and env.web.hits("r.jina.ai") == [] and "verify_cap" in out["reasons"] and "jina" not in out["spent"]


def test_a_company_s_last_verification_waits_for_its_own_site(env):
    d = "silvermoorcapital.test"
    contact = f"https://www.{d}/contact"
    env.web.serper = organic(("https://dayton-investors.test/list", "Dayton cash buyers",
                              f"Silvermoor Capital Partners quinn@{d} robin@{d} casey@{d}"),
                             (contact, "Contact | Silvermoor Capital Partners", "We buy houses in Dayton"))
    env.web.jina[contact] = page("Silvermoor Capital Partners", f"Email offers@{d} or call (937) 555-0140")
    env.verdicts[f"offers@{d}"] = env.ce.SAFE
    out = env.ce.find_company_contact("Silvermoor Capital Partners LLC", domain=d, city="Dayton", state="OH", now=NOW, want_phone=False)
    assert (out["email"], out["source"], out["evidence_url"]) == (f"offers@{d}", "jina", contact)
    assert env.verified[-1] == f"offers@{d}" and len(env.verified) == 3 and f"casey@{d}" not in env.verified
    env.fls.reset_run_state()                                           # the site printed no address: the one that waited is verified
    env.verified.clear()
    env.web.jina[contact] = page("Silvermoor Capital Partners", "Call (937) 555-0140")
    out = env.ce.find_company_contact("Silvermoor Capital Partners LLC", domain=d, city="Dayton", state="OH", now=NOW + timedelta(days=31),
                                      want_phone=False)
    assert env.verified == [f"quinn@{d}", f"robin@{d}", f"casey@{d}"] and out["verdict"] == env.ce.FAIL_CLOSED


def test_out_of_time_or_without_a_full_name_nothing_is_spent(env, monkeypatch):
    out = agent(env, name="Quinn")
    assert out["reasons"] == ["no_full_name"] and env.web.calls == []
    for team in ("The Sample Team", "Samplecrest Realty Group", "Sample Homes"):
        assert agent(env, name=team)["reasons"] == ["team_name"] and env.web.calls == []
    agent(env, name="Quinn Sample, REALTOR", want_phone=False)
    assert env.web.hits("email-finder")[0][2]["params"] == {"first_name": "quinn", "last_name": "sample", "domain": OFFICE}
    env.web.calls.clear()
    ticks = iter([0.0] + [10_000.0] * 50)
    monkeypatch.setattr(env.ce, "CLOCK", lambda: next(ticks))
    out = agent(env, name="Robin Tester", want_phone=False)                 # nothing cached for this agent: every step would be paid
    assert env.web.calls == [] and "out_of_time" in out["reasons"] and out["spent"] == {}


def test_a_lookup_never_raises(env, monkeypatch):
    monkeypatch.setattr(env.ce, "_hunter", lambda *a, **k: (_ for _ in ()).throw(KeyError("boom")))
    out = agent(env, want_phone=False)
    assert out["email"] is None and "error:KeyError" in out["reasons"]


# =============================================================================================================================
# the verifier breaker (2026-12-04): nothing is bought once the verifier can't answer
# =============================================================================================================================
def test_a_down_verifier_buys_no_lookup_step_at_all_when_only_an_e_mail_is_wanted(env, monkeypatch):
    """engine.free_lead_sourcing.verifier_down(): VERIFIER_DOWN_AFTER live verifications in a row failed closed in this process (every
    provider out of credit or unreachable). Nothing a paid search found now could be verified SAFE, so no paid step is bought."""
    fls, ce = env.fls, env.ce
    env.web.finder = {"data": entry("qsample@samplecrest.test")}
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty", "quinn.sample@gmail.com"))
    monkeypatch.setattr(fls, "_VERIFY_STREAK", fls.VERIFIER_DOWN_AFTER)
    assert fls.verifier_down()
    out = agent(env, want_phone=False)
    assert env.web.calls == [] and env.verified == [] and out["email"] is None and "verifier_unavailable" in out["reasons"]
    out = ce.find_company_contact("Sample Holdings LLC", domain="sampleholdings.test", want_phone=False, now=NOW)
    assert env.web.calls == [] and "verifier_unavailable" in out["reasons"]
    # a dry run reads cached verdicts only (no verifier call, nothing bought): the breaker does not apply to it
    assert "verifier_unavailable" not in agent(env, want_phone=False, dry=True)["reasons"]
    # wanting a phone still reads pages (a phone needs no verifier), but buys no Hunter search and verifies nothing
    env.fls.reset_run_state()
    monkeypatch.setattr(fls, "_VERIFY_STREAK", fls.VERIFIER_DOWN_AFTER)
    agent(env, want_phone=True)
    assert not env.web.hits("hunter.io") and env.verified == []


def test_the_failure_that_trips_the_breaker_ends_the_lookup_before_the_next_paid_step(env, monkeypatch):
    fls = env.fls
    env.web.finder = {"data": entry("qsample@samplecrest.test")}
    env.web.serper = organic(("https://ohio-agents.test/q", "Quinn Sample, Samplecrest Realty", "quinn.sample@gmail.com"))
    monkeypatch.setattr(env.ce, "_verify", lambda e: (env.verified.append(e), fls.verify_email(e))[1])     # through the real wrapper ...
    monkeypatch.setattr(fls, "_verify_patiently", lambda ev, email, cache: {"verdict": fls.FAIL_CLOSED})  # ... where no provider answers
    monkeypatch.setattr(fls, "_VERIFY_STREAK", fls.VERIFIER_DOWN_AFTER - 1)
    out = agent(env, want_phone=False)
    assert env.verified == ["qsample@samplecrest.test"] and fls.verifier_down()           # Hunter's find was the third failure in a row
    assert not env.web.hits("google.serper.dev") and not env.web.hits("tavily") and not env.web.hits("r.jina.ai")
    assert out["verdict"] == env.ce.FAIL_CLOSED and "verifier_unavailable" in out["reasons"]


def test_the_breaker_counts_live_failures_in_a_row_and_any_live_answer_resets_it(env, monkeypatch):
    fls = env.fls
    answers: list[dict] = []
    monkeypatch.setattr(fls, "_verify_patiently", lambda ev, email, cache: answers.pop(0))
    fail, cached_safe, live_safe = {"verdict": fls.FAIL_CLOSED}, {"verdict": fls.SAFE, "cached": True}, {"verdict": fls.SAFE, "cached": False}
    answers += [fail, fail, cached_safe, fail]
    for _ in range(4):
        fls.verify_email("someone@example.test")
    assert fls.verifier_down()                                     # a cached SAFE proves nothing about the providers: the streak stands
    answers += [live_safe]
    assert fls.verify_email("someone@example.test") == fls.SAFE and not fls.verifier_down()
    answers += [fail, fail, fail]
    for _ in range(3):
        fls.verify_email("someone@example.test")
    assert fls.verifier_down()
    fls.reset_run_state()                                          # a new process starts with a clean count (tests reset it)
    assert not fls.verifier_down()
