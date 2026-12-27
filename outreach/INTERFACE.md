# External communication boundary

The acquisitions application decides which property, buyer or transaction needs attention. The communication service schedules outbound email and SMS and returns evidence of what happened. The application retains ownership of people, properties, conversations, pricing, permissions, contracts, deadlines and financial records.

## Interfaces

| Direction | Information exchanged | Result |
|---|---|---|
| Application → communication service | Decision ID and revision, contact, property and lead IDs, thread, channel, intended sender, address or number, reviewed wording, timing, permission and restriction evidence | A scheduled item, an existing item with the same key, or a reason to hold |
| Communication service → providers | One authorized message through its designated mailbox or assigned number, with a correlation ID | A submission reference, refusal or uncertain result |
| Providers and operators → communication service | Incoming message, delivery notice, bounce, unsubscribe, SMS stop or manual reply with source ID, timestamp, participants and supporting evidence | A deduplicated observation associated with a conversation, or an exception for review |
| Communication service → application | Linked event, classification, evidence reference, delivery state, restriction, outstanding question or deadline | The application updates relationship state, assigns review and decides the next action |

## Scheduled outbound communication

The queue releases due work within the approved sender’s daily allowance and the recipient’s local contact window. Before submission the service checks identity, current permission, restrictions, recent activity and available budget. SMS requires a mobile result from a number lookup. A landline can be considered for email only when an independently approved email address is available. Unresolved line types remain on hold. A submission with an uncertain result waits for reconciliation before another attempt.

## Ingestion and classification

The service verifies signed SMS events, normalizes addresses and telephone numbers, and matches events by source, message and conversation identifiers. Repeated events have one business effect. Opt-outs update restrictions immediately. The service separates questions, interest, objections, negotiation signals, delivery failures and manual responses. Ambiguous matches enter review. A provider’s acceptance and a confirmed delivery are recorded separately.

## Negotiation and closing

The application reviews counteroffers against property evidence, buyer criteria and approved financial limits. It returns approved communication decisions to the queue. Signed agreements, buyer commitments, deposits, title updates, settlement documents and bank receipts remain separate milestones. The application reconciles net proceeds against cleared funds before treating capital as available for another acquisition.

**Design capacity** is approximately 1,500 events per day across 1,000 email and 500 SMS events. This measure includes inbound activity, status changes and reconciliation. Actual outbound volume depends on approvals, sender limits, cost and delivery conditions.
