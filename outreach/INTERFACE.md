# External communication boundary

The acquisitions application chooses the property, recipient and business purpose. It supplies reviewed wording and the earliest contact time. The communication service queues scheduled outbound communication, records what providers and people report, and returns that evidence to the application.

## Interfaces

| Direction | Information exchanged |
|---|---|
| Application to service | Decision ID and revision, lead, property, contact and thread references, verified address or number, local time zone, restrictions, reviewed wording, due time and expiry. An offer includes its amount and current valuation reference. |
| Service to sender | One eligible recipient, the approved property-specific inquiry and a unique message reference. Email uses the existing mailboxes. SMS uses one assigned number. |
| Providers and staff to service | Replies, manual actions, delivery updates, bounce reports and contact restrictions, each with a source ID and supporting evidence. |
| Service to application | Queue status, submission reference, verified delivery or unresolved outcome, classification, restriction, outstanding question and response deadline. |

## Recipient eligibility

The service checks the recipient at admission and immediately before sending. Each result is recorded.

* Email requires valid syntax, a domain that accepts mail through an MX record, sender identification and a property reference. Suppressions, hard bounces and unsubscribes exclude the address. The recipient domain must be clear of its cooldown.
* SMS requires a valid E.164 number classified as mobile by Telnyx Number Lookup, a property reference, sender identification in the first clause and “Reply STOP to opt out” on first contact. Suppressed numbers and prior STOP requests are excluded. Contact runs from 8 a.m. up to 9 p.m. on recipient-local business days. A message must fit one segment and 160 characters, with a segment available that day. A landline can be considered for a separately reviewed email. Unknown line types wait for evidence.

Missing opt-in evidence alone does not change this screen. The host separately controls final submission. Provider policy and registration context is available in the [Telnyx messaging guide](https://developers.telnyx.com/docs/messaging) and [Google sender guidelines](https://support.google.com/a/answer/81126).

## Scheduling and capacity

The outbound target is **1,000 emails and 50 SMS per business day** at full volume. The pilot uses one business mailbox and one number. The full roster has four Gmail and six business mailboxes plus that number. The primary mailbox stays on hold. Quiet periods and capacity limits defer work. Uncertain submissions require investigation before another attempt.

The engineering workload is **1,500 events per day**. One test combines 1,050 outbound events with 450 inbound messages, status updates, retries and reconciliations. A separate processing test handles 1,000 email and 500 SMS events. The service records provider acceptance and delivery independently.

## Ingestion, negotiation and closing

Repeated source events have one effect. A stop request immediately restricts the contact. The service routes questions, interest, objections, counteroffers and uncertain matches for review. The application recalculates the ceiling before each offer. Missing evidence or an excessive amount blocks the offer. The application owns agreements, title, settlement and reconciliation of cleared net proceeds before reinvestment.
