# Reverse wholesaling: buy-box collection and seller matching (v7.1, 2026-12-11)

Four ready-to-paste prompts. Each returns JSON in the scout-drop schema so the result can be e-mailed to yourself as
`[ROUTINE-BUYERS] <City>` / `[ROUTINE-LEADS] <City>` (engine/routine_ingest.py) or saved as a drop file for
`scripts/ingest_scout_batch.py`. Everything that comes back is verified by code (verify_deal, the e-mail verifier, live DNS,
the state gate) and lands HELD. Nothing is sent from these results without `--release`.

Hard rules every prompt repeats (never remove): no street address, lockbox, agent contact or exact price goes to a buyer
before they reply "Confirmed"; Michigan and Alabama are buy-box-only (no street, ZIP, price or photo); Pennsylvania, New
Jersey, Illinois, Oklahoma, South Carolina are never worked; state disclosures (Ohio R.C. 5301.95, Indiana IC 32-21-16.5-4,
Tennessee) stay; earnest money is at most $1,000 a deal; the owner signs every contract; texts are only sent by hand after a
Do-Not-Call check; any profit of $1,000 or more is a deal worth doing.

Buy-box fields the desk stores (engine/buy_box.py): metros, zips (only_zips when they said "only"), price_min, price_max,
max_pct_arv, beds_min, baths_min, products (sfh / multi / condo / land), units_max, condition (light / medium / heavy),
tenant_ok, close_days, funding (cash / hard money), pof (on_file / claimed), exits (flip / rental), capacity per month,
exclusions. A box is LOCKED when the buyer themself stated location, price, product and condition within 60 days.

---

## 1. Duet (spreadsheet agent): buy-box columns for the Duet Buyers sheet

```
You maintain the "Duet Buyers" Google Sheet for an investor who assigns as-is houses to cash buyers in Ohio, Indiana,
Michigan, Wisconsin, Tennessee, Alabama and Texas. Add (or fill) these columns for every row, keeping every existing column:
"Buy box" (the buyer's own words, quoted, from their website, a forum post, a press page or their own e-mail; never
invented), "ZIPs" (5-digit ZIPs they name, comma separated), "Price range" ("$40,000-$120,000" or "65% of ARV"),
"Product" (SFH / 2-4 units / both), "Rehab level" (light / medium / heavy), "Tenants OK" (yes / no / blank),
"Close speed" (days), "Proof of funds" (on file / claimed / blank), "Recent closings" (count of recorded purchases in
the last 12 months if a public record shows it, with the source link), "Source link" (the exact page).
Rules: only business contact details printed by the company itself (no people-search sites, no guessed e-mail patterns, no
role inboxes like info@ or sales@). Leave a cell blank rather than guess. Flag any row whose company says "signed deals
only" in Notes. Do not add any row in PA, NJ, IL, OK or SC. Return a summary: rows updated, rows with a full buy box
(location + price + product + rehab), rows missing each field.
```

## 2. ChatGPT (deep research): locked buy boxes by metro

```
Research active cash home buyers (fix-and-flip and buy-and-hold companies, not agents or wholesalers) in <METRO>, <STATE>.
For each, find what they publicly say they buy. Output JSON only:
{"buyers": [{"company": "", "name": "", "email": "", "phone": "", "market": "<METRO>", "state": "<ST>",
  "buy_box": "<their own words, quoted>", "zips": ["....."], "price_max": 0, "price_min": 0, "max_pct_arv": 0.0,
  "products": ["sfh"|"multi"], "condition": ["light"|"medium"|"heavy"], "tenant_ok": true|false|null,
  "close_days": 0, "recent_closings_12m": 0, "evidence_url": "", "source_url": ""}]}
Rules: 15-30 buyers; an e-mail only if printed on the company's own site or its official profile (no people-search sites, no
guessing, no info@/sales@/office@); every number must appear on the cited page or be left 0 / null; prefer buyers with
recorded purchases in the last 12 months (county records or deed-sale datasets) and say where you saw them; skip anyone
who says they only buy signed contracts. No PA, NJ, IL, OK, SC buyers.
```

## 3. Grok (live web / X): who is buying right now

```
Find investors posting in the last 30 days that they are actively buying houses in <METRO>, <STATE> (X posts, Facebook
investor groups that are public, BiggerPockets, company blogs). For each, quote the post's buy criteria verbatim, give the
post link and date, the company name, and the business e-mail or phone the poster published themselves. Output JSON only
in this shape: {"buyers": [{"company": "", "name": "", "email": "", "phone": "", "market": "", "state": "",
"buy_box": "<verbatim>", "zips": [], "price_max": 0, "close_days": 0, "evidence_url": "", "posted_at": "YYYY-MM-DD"}]}
Rules: no private individuals' home addresses or personal phones; no guessed e-mails; no wholesalers asking for deals to
re-sell; mark "signed_deals_only": true when they say so. Leave unknown fields empty.
```

## 4. Perplexity (cited search): sellers that fit locked buy boxes

```
I have cash buyers with these buy boxes (one per line): <PASTE `python -m engine.reverse_wholesale --demand --json` OUTPUT:
metro, state, ZIPs, median max price, products>. For each box, find 5-10 CURRENTLY LISTED houses (MLS listings on public
portals) that fit: in the listed ZIPs, the product type, asking price at or under 1.2x the box's max price, 45+ days on
market or a price cut, and listing words that read as a fixer (as-is, needs work, estate, investor special, tenant
occupied). Skip bank-owned (REO), short sales, auctions, condos unless the box says condo, new construction and anything in
PA, NJ, IL, OK, SC. Output JSON only:
{"deals": [{"address": "", "city": "", "state": "", "zip": "", "list_price": 0, "beds": 0, "baths": 0, "sqft": 0,
  "days_on_market": 0, "price_cut": true|false, "units": 1, "agent_name": "", "agent_email": "", "agent_phone": "",
  "brokerage": "", "listing_url": "", "fits_box": "<metro + which fields matched>", "arv_comps": [{"address": "",
  "sold_price": 0, "sold_date": "", "sqft": 0}], "est_rehab": 0}]}
Rules: the agent's e-mail only when printed on the listing or their brokerage's own page (no guessing); every price must
be on the cited page; comps must be sold within 6 months, within 1 mile, similar size. Michigan and Alabama deals are
never shared with buyers by street: that is the desk's job, not yours. Do not contact anyone.
```
