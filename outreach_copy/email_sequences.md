# High-Deliverability Email Copy Library

**Send format:** plain text only. No images, tracking pixels, attachments, or link shorteners in Touch 1.  
**Renderer:** replace every `{{merge_field}}`; reject unresolved fields. The sample context in `templates.json` is synthetic and exists only for validation.  
**Suppression:** stop the sequence on any reply, opt-out, bounce, or signed contract. Include the physical postal address and honor opt-outs within the CAN-SPAM deadline.  
**SMS is separate:** an email reply is not SMS consent.  

## State-law operating notes

- **Ohio:** R.C. 5301.95 takes effect March 2, 2026. For a wholesaler acting as grantee of one-to-four-unit residential property, the separate boldface 12-point disclosure must be delivered and signed/dated by owner and wholesaler before a binding contract. The agent email is not a substitute. Use `outreach_copy/legal/ohio_rc_5301_95_disclosure.html` for the separate form. [Official statute](https://codes.ohio.gov/ohio-revised-code/section-5301.95).
- **Indiana:** IC 32-21-16.5-4 requires the verbatim lead and legal names in covered solicitations by an unlicensed real estate solicitor. The Indiana variants carry the verbatim lead and both legal names in every touch. The renderer rechecks the actual 299-character SMS limit; if a legal-name pair is too long, the send is rejected rather than truncating the disclosure. [Official 2026 Indiana Code, Chapter 16.5 PDF](https://iga.in.gov/ic/2026/Title_32/Article_21/Chapter_16.5.pdf).
- These are operational templates, not a legal opinion about licensing, exemptions, agency, MLS rules, or a particular contract. Have Ohio and Indiana counsel approve the final forms and your actual acquisition structure before use.

## Listing agent — on-market high-DOM / price-cut fixer

**Cadence:** Day 1, 4, 9, 16; stop on reply, opt-out, or contract.

### Base sequence

#### Touch 1 — Day 1

**Subject:** `{{property_address}}: terms and four facts`

```text
Hi {{agent_first_name}},

I am a principal investor, not a broker seeking a listing. I will state in the offer whether I will take title or assign the contract, and I will not market the property before I control it.

For {{property_address}}, my written terms are:
- {{emd_amount}} refundable earnest money, deposited within three business days of acceptance;
- a 10-business-day inspection period, with access coordinated through you;
- no financing contingency;
- closing on {{close_date}} through the seller's preferred title company.

Four facts would let me underwrite it today:
1. Is the property vacant, owner-occupied, tenant-occupied, or an estate/probate sale? If probate, has the fiduciary been appointed?
2. What is known about the roof, HVAC, electrical, plumbing, water heater, and foundation? Can you share the seller disclosure, interior photos, or a walkthrough video?
3. Is the current guidance a gross contract price or a net-to-seller floor after commission and concessions? What is that exact number?
4. Would the seller require me to take title, or is a documented assignment or simultaneous double close acceptable?

If the seller does not work with assignors, say so and I will respond with a principal-purchase structure or close the file.

{{sender_name}}
{{sender_phone}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 2 — Day 4

**Subject:** `Re: {{property_address}}: terms and four facts`

```text
Hi {{agent_first_name}} — bumping this once in case the disclosure or photo request got buried.
If {{property_address}} is still available, the net floor and access details are the only items I need to decide.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 3 — Day 9

**Subject:** `Re: {{property_address}}: terms and four facts`

```text
Hi {{agent_first_name}},

The move to {{current_list_price}} after {{days_on_market}} days is why I rechecked the file. I rebuilt the number from closed renovated sales, not competing active listings.

I can offer {{target_offer}} with the same deposit, inspection, and closing terms. Is there a documented net floor between that number and the current ask, or a seller repair credit that would change the math?

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 4 — Day 16

**Subject:** `Re: {{property_address}}: terms and four facts`

```text
Hi {{agent_first_name}},

I will close my file on {{property_address}} after this note. If the seller's position has changed, send the net floor and I will give you a yes or no.

Separately, if you have a coming-soon or pocket listing in {{renovated_zip}} with a dated roof and HVAC, I will review it on the same written terms. Only share it if your brokerage and MLS rules permit; I do not need confidential seller information to start.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

### OH variant

Touch 1 below replaces base Touch 1. Touches 2–4 are the base versions above; the separate pre-contract disclosure is still mandatory when the statute applies.

#### Touch 1 — Day 1

**Subject:** `{{property_address}}: Ohio terms and four facts`

```text
Hi {{agent_first_name}},

I am a principal investor, not a broker seeking a listing. I will state in the offer whether I will take title or assign the contract, and I will not market the property before I control it.

For {{property_address}}, my written terms are:
- {{emd_amount}} refundable earnest money, deposited within three business days of acceptance;
- a 10-business-day inspection period, with access coordinated through you;
- no financing contingency;
- closing on {{close_date}} through the seller's preferred title company.

Four facts would let me underwrite it today:
1. Is the property vacant, owner-occupied, tenant-occupied, or an estate/probate sale? If probate, has the fiduciary been appointed?
2. What is known about the roof, HVAC, electrical, plumbing, water heater, and foundation? Can you share the seller disclosure, interior photos, or a walkthrough video?
3. Is the current guidance a gross contract price or a net-to-seller floor after commission and concessions? What is that exact number?
4. Would the seller require me to take title, or is a documented assignment or simultaneous double close acceptable?

Ohio process: if this is a one-to-four-unit residential property and I am a wholesaler acting as grantee under R.C. 5301.95, I will deliver the separate statutory disclosure in boldface type of at least 12 points and obtain the record owner's and wholesaler's signatures before any binding contract. If that required disclosure was not made, the owner may cancel before escrow closes without penalty.

{{sender_name}}
{{sender_phone}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

### IN variant

#### Touch 1 — Day 1

**Subject:** `{{property_address}}: Indiana terms and four facts`

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}. Expected purchaser: {{expected_purchaser_legal_name}}.

Hi {{agent_first_name}},

I am a principal investor, not a broker seeking a listing. I will state in the offer whether I will take title or assign the contract, and I will not market the property before I control it.

For {{property_address}}, my written terms are:
- {{emd_amount}} refundable earnest money, deposited within three business days of acceptance;
- a 10-business-day inspection period, with access coordinated through you;
- no financing contingency;
- closing on {{close_date}} through the seller's preferred title company.

Four facts would let me underwrite it today:
1. Is the property vacant, owner-occupied, tenant-occupied, or an estate/probate sale? If probate, has the personal representative been appointed?
2. What is known about the roof, HVAC, electrical, plumbing, water heater, and foundation? Can you share the seller disclosure, interior photos, or a walkthrough video?
3. Is the current guidance a gross contract price or a net-to-seller floor after commission and concessions? What is that exact number?
4. Would the seller require me to take title, or is a documented assignment or simultaneous double close acceptable?

{{sender_name}}
{{sender_phone}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 2 — Day 4

**Subject:** `Re: {{property_address}}: Indiana terms and four facts`

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}. Expected purchaser: {{expected_purchaser_legal_name}}.

Hi {{agent_first_name}} — bumping this once in case the disclosure or photo request got buried.
If {{property_address}} is still available, the net floor and access details are the only items I need to decide.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 3 — Day 9

**Subject:** `Re: {{property_address}}: Indiana terms and four facts`

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}. Expected purchaser: {{expected_purchaser_legal_name}}.

Hi {{agent_first_name}},

The move to {{current_list_price}} after {{days_on_market}} days is why I rechecked the file. I rebuilt the number from closed renovated sales, not competing active listings.

I can offer {{target_offer}} with the same deposit, inspection, and closing terms. Is there a documented net floor between that number and the current ask, or a seller repair credit that would change the math?

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 4 — Day 16

**Subject:** `Re: {{property_address}}: Indiana terms and four facts`

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}. Expected purchaser: {{expected_purchaser_legal_name}}.

Hi {{agent_first_name}},

I will close my file on {{property_address}} after this note. If the seller's position has changed, send the net floor and I will give you a yes or no.

Separately, if you have a coming-soon or pocket listing in {{renovated_zip}} with a dated roof and HVAC, I will review it on the same written terms. Only share it if your brokerage and MLS rules permit; I do not need confidential seller information to start.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

## Reverse-wholesaling — active 2026 flip listing agents

**Cadence:** Day 1, 5, 11; never send an uncontracted address.

### Base sequence

#### Touch 1 — Day 1

**Subject:** `Buyer criteria behind {{listing_address}}`

```text
Hi {{agent_first_name}},

Your active 2026 renovated listing at {{listing_address}} matches the finish level the repeat-buyer bench I am building tracks in {{renovated_zip}}. I am not asking for seller information.

I would rather learn your buyers' criteria before I have a contracted property. Which renovated homes are hardest for them to find: ZIPs, year built, bed/bath count, rehab tier, maximum price, and close speed?

If a buyer missed out on {{listing_address}}, I can keep that buy box for future contracted matches. I will state the assignment fee and access terms up front and will never send an address I do not control.

{{sender_name}}
{{sender_phone}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 2 — Day 5

**Subject:** `Re: Buyer criteria behind {{listing_address}}`

```text
Hi {{agent_first_name}},

One useful filter: are your buyers looking for turnkey retail-finish flips, light-rehab value-add, or full-gut projects?

My underwriting starts with closed renovated sales, then subtracts repairs, buyer costs, and the assignment fee. I do not use active list prices as ARV. Send one buyer's buy box and I will score only contracted files against it.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 3 — Day 11

**Subject:** `Re: Buyer criteria behind {{listing_address}}`

```text
Hi {{agent_first_name}},

I will close the loop after this note. If you or a buyer client wants a first look at contracted assignments in {{renovated_zip}}, reply with ZIPs, year built, rehab tier, ARV formula, maximum price, proof-of-funds contact, and close speed.

I only circulate properties under a signed contract, with marketing permitted by the contract and all required disclosures delivered. No uncontracted addresses and no confidential seller details.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

## Repeat local cash-buyer LLC — institutional buy-box onboarding

**Cadence:** Day 1, 4, 10; stop on reply or opt-out.

### Base sequence

#### Touch 1 — Day 1

**Subject:** `{{buyer_llc}} buy box for {{market}}`

```text
Hi {{buyer_first_name}},

I saw {{buyer_llc}}'s acquisition at {{recent_acquisition}} and am updating my local buyer bench. I send only properties under signed contract, with no daisy-chained addresses.

Before I send a match, please confirm:
- ZIPs and any exclusions;
- minimum year built and bed/bath count;
- rehab tier: turnkey, light, medium, or full gut;
- ARV formula and data source;
- maximum assignment price and acceptable assignment fee;
- close speed, earnest money, and proof-of-funds contact.

My file includes the seller contract, my assignment agreement, the fee, access terms, title contact, and the repair assumptions. My ARV starts with closed renovated comps, not active listings.

{{sender_name}}
{{sender_phone}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 2 — Day 4

**Subject:** `Re: {{buyer_llc}} buy box for {{market}}`

```text
Hi {{buyer_first_name}},

You can reply in this exact format:
ZIPs:
Year built:
Rehab tier:
ARV formula:
Maximum assignment price:
Close speed and EMD:
Proof-of-funds contact:

I will score each contracted file against those fields and send only matches. If the file does not clear your formula, you will not receive a follow-up asking you to stretch.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```

#### Touch 3 — Day 10

**Subject:** `Re: {{buyer_llc}} buy box for {{market}}`

```text
Hi {{buyer_first_name}},

I will close the onboarding loop after this note. Should I keep {{buyer_llc}} on the contracted-file list for {{market}}, pause it, or remove it?

If your criteria changed, the same seven-line buy-box reply is enough. I will not add your team to a general blast list.

{{sender_name}}

{{sender_legal_name}}
{{postal_address}}
If you'd rather I not email you again, just let me know.
```
