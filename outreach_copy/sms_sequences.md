# Compliant Two-Way SMS Copy Library

Every template below renders below 300 characters with the synthetic sample context; the renderer rechecks the actual values before send. Each includes the required opt-out sentence.  
**Hard gate:** send only with recorded SMS permission or an active inbound SMS session. A business-line listing or an email reply alone is not SMS consent.  
**Runtime gate:** 8:00 AM–8:00 PM recipient-local time, global DNC check, three messages per recipient per local day by default, and sender caps. STOP/UNSUBSCRIBE writes the global DNC ledger before the negotiator sees the event.  
**Indiana:** the statutory lead remains in every touch. If actual legal names make a message 300 characters or longer, the send is rejected rather than truncating the disclosure.

## Ohio listing-agent business-line sequence

**Consent gate:** Send only to a business line with recorded SMS permission or an active inbound SMS session.

### Touch 1 — Day 1 · 228 rendered characters

```text
Hi {{agent_first_name}}, {{sender_name}} with {{sender_legal_name}}. Is {{property_address}} still available? After commission and concessions, what net floor should I underwrite? I can keep the thread by email or text.
```

### Touch 2 — Day 4 · 201 rendered characters

```text
Hi {{agent_first_name}}, following up on {{property_address}}. Can you share the seller disclosure and the roof/HVAC ages, or tell me who can? I will keep the rest of the diligence in the email thread.
```

### Touch 3 — Day 9 · 185 rendered characters

```text
Hi {{agent_first_name}}, I can close my file on {{property_address}} if the numbers no longer fit. Is there a revised net floor, or should I mark it passed? A one-line answer is enough.
```

## Indiana listing-agent sequence with verbatim statutory lead

**Consent gate:** Send only to a business line with recorded SMS permission or an active inbound SMS session. The disclosure is included in every touch.

### Touch 1 — Day 1 · 269 rendered characters

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}; expected purchaser: {{expected_purchaser_legal_name}}. Is {{property_address}} available, and what net floor should I underwrite?
```

### Touch 2 — Day 4 · 269 rendered characters

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}; expected purchaser: {{expected_purchaser_legal_name}}. For {{property_address}}, can you share the disclosure and roof/HVAC ages?
```

### Touch 3 — Day 9 · 273 rendered characters

```text
This solicitation is not from a licensed real estate professional. Unlicensed solicitor: {{solicitor_legal_name}}; expected purchaser: {{expected_purchaser_legal_name}}. Should I keep {{property_address}} active at a revised floor or close my file?
```

## Repeat cash-buyer LLC buy-box check

**Consent gate:** Send only after the buyer opts into text updates or starts an SMS conversation.

### Touch 1 — Day 1 · 200 rendered characters

```text
Hi {{buyer_first_name}}, {{sender_name}} with {{sender_legal_name}}. Are you still buying in {{renovated_zip}}? Reply with year built, rehab tier, ARV formula, max price, and close speed. I only send contracted files.
```

### Touch 2 — Day 4 · 198 rendered characters

```text
Hi {{buyer_first_name}}, one buy-box check for {{buyer_llc}}: turnkey, light rehab, or full gut? My underwriting uses closed renovated comps, then subtracts repairs, buyer costs, and the assignment fee.
```

### Touch 3 — Day 10 · 138 rendered characters

```text
Hi {{buyer_first_name}}, should I keep {{buyer_llc}} on the contracted-file list for {{renovated_zip}}, pause it, or close it? A one-line reply is enough.
```

## Warm-thread SMS nudge after an email reply stalls for 24 hours

**Consent gate:** An email reply alone is not SMS consent. Send only when the contact has separately opted into SMS or started the SMS thread.

### Touch 1 — Day 2 · 186 rendered characters

```text
Hi {{agent_first_name}}, following up on your email about {{property_address}}. Would you like me to keep the file active, revise the number, or close it? We can stay on email if easier.
```

### Touch 2 — Day 3 · 163 rendered characters

```text
Hi {{agent_first_name}}, the open item on {{property_address}} is {{missing_fact_short}}. Can you answer here, or should I keep the thread on email and check back tomorrow?
```

### Touch 3 — Day 5 · 155 rendered characters

```text
Hi {{agent_first_name}}, I will close the loop on {{property_address}} after this note. Reply keep, revise, or pass and I will update the file accordingly.
```
