"""Gather public records and attributable search results before paid, ZIP-specific research."""
import re

from engine import ceo_research_tools, contact_enrichment as contacts, free_lead_sourcing as fls, public_data_enricher as public

ACTOR = "apify/website-content-crawler"


def evidence(market,now):
    city = str(market.get("city") or market.get("key") or market.get("market") or "")
    state = str(market.get("state") or "")
    zips = market.get("zips") or [market.get("zip") or ""]
    zip_code = str(zips[0]) if zips else ""
    county = market.get("county_fips") or public.market_county_for({**market,"city":city})
    notes = {"city":city,"state":state,"zip":zip_code,"county":county,"pages":[]}
    if county:
        notes["hud"] = public.hud_fmr(county,zip_code)
        notes["velocity"] = public.fred_velocity(county)
    run = contacts._Run(now=now,dry=False,caps=contacts.provider_caps())
    query = f'{city} {state} {zip_code} "back on market" OR "estate sale" OR "as-is" duplex price reduced listed for sale'
    result = contacts._tavily(run,query) or {}
    links = [item.get("url") for item in result.get("results",[]) if isinstance(item,dict)]
    if len(links)<3:
        result = contacts._serper(run,query) or {}
        links += [item.get("link") for item in result.get("organic",[]) if isinstance(item,dict)]
    for url in dict.fromkeys(filter(None, links)):
        if ceo_research_tools.url_problem(url) or len(notes["pages"])>=3:
            continue
        if not contacts._robots_ok(url)[0] or contacts._site_refused(run,url):
            continue
        page = contacts._page(run,url)
        text = page[0] if page else ""
        if not text and not contacts._site_refused(run,url) and fls._env_key("APIFY_API_TOKEN") and not notes.get("apify"):
            # Scope the crawler to the already public, robots-permitted URL and the existing monthly spend ceiling.
            got = fls.apify_run(ACTOR,{"startUrls":[{"url":url}],"maxCrawlDepth":0,"maxCrawlPages":1,
                                "respectRobotsTxtFile":True,"crawlerType":"cheerio","saveMarkdown":True},
                                max_charge_usd=.04,timeout_s=30,memory_mb=512)
            notes["apify"] = got.get("reason") or "queried"
            data = got.get("run") or {}
            dataset = data.get("defaultDatasetId")
            if got.get("ok") and dataset and re.fullmatch(r"[A-Za-z0-9]+",dataset):
                try:
                    resp = fls._http("GET", f"{fls.APIFY_BASE}/datasets/{dataset}/items",params={"limit":1},
                                     headers={"Authorization":"Bearer "+fls._env_key("APIFY_API_TOKEN")})
                    rows = resp.json() if resp.status_code==200 else []
                    if rows and rows[0].get("url")==url:
                        text=str(rows[0].get("markdown") or rows[0].get("text") or "")
                except (ValueError,OSError):
                    pass
        notes["pages"].append({"url":url,"extract":text[:900]})
    return notes


def listing_status(row,now):
    """Recheck the property's existing source URL only. Search-result snippets never establish freshness."""
    url = str(row.get("listing_url") or row.get("source_url") or row.get("url") or "")
    if not url or ceo_research_tools.url_problem(url):
        return ""
    run=contacts._Run(now=now,dry=False,caps=contacts.provider_caps())
    page = contacts._page(run, url, fresh=True)
    if not page:
        return ""
    words=lambda text:" ".join(re.findall(r"[a-z0-9]+",str(text).casefold()))
    header=words(page[0][:1800])
    if not row.get("street") or not row.get("zip") or words(row["street"]) not in header or str(row["zip"]) not in header:
        return ""
    status=re.findall(r"(?im)^\s*(?:\*\*)?(?:listing |property |MLS )?status(?:\*\*)?\s*[:|]\s*\**(active|for sale|pending|contingent|under contract|sold|off.market|withdrawn)\b",page[0][:3500])
    return status[0].lower() if len(set(status))==1 else ""
