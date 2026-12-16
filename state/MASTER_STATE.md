# v8.0.1 · Autonomous Chief-of-Staff

## Activation on wholesale-vm

After updating the checkout, run `bash deploy/activate_v801.sh` there as the service user.
The command requires the active Cloud marker and sudo access to install the timer.
It applies the locked ledger repair, runs the five live smoke checks, then installs
the timer and restarts the timer and sender. A smoke failure stops activation before
the service changes. Repeating the repair is safe.

For a read-only preview use `.venv/bin/python scripts/v80_state_cleanup.py --dry-run`.
The repair expires pending and reserved buyer pitches older than two hours on active
contracts and buyer hunts. It restores the locked Hamilton bedroom count and buyer
price, retires the duplicate title subject, and retires the unsigned Seymour listing
with the existing-contract reply. It keeps the original rows and message history.

## Operator mail

The brain timer and the national sender share one SQLite schedule in
`state/ceo_actions.db`. The 60-second job runs every quarter hour from 08:00
through 20:00 America/New_York, including weekends. The 08:30 slot sends a brief
only when a mandatory seller action is due. Urgent closing and account actions
are grouped by property or account. A new urgent event can alert immediately.
Unchanged actions wait at least 24 hours between messages.

- Preview with `.venv/bin/python -m engine.ceo_actions --dry-run`. This shows
  pending mail regardless of hour and uses an in-memory copy of the task database.
- `.venv/bin/python -m engine.ceo_actions --run` processes the current slot.
  The only recipient is the configured operator. No offer, payment, signature,
  buyer communication, or seller communication is submitted by this command.
- Deal alerts require ten verified metro buyers. Seller tasks require a known
  floor below the pricing ceiling. Signed contracts only generate closing tasks.
  Unmatched property mail stays out of the operator inbox.
- Sources include the deal and escrow ledgers, calls owed, the buyer registry,
  three days of read-only Gmail inbox messages, the sender's Gmail Sent header
  cache and SMS history. Completion requires matching evidence. Archived or
  filtered tasks without proof are inactive. A call note can close a call.
  Signing confirmations must match the platform, property and document.
- The SMTP reservation is durable. Definite refusals can retry. An ambiguous
  result stays reserved through the cooldown to avoid double delivery.

This release note is the only tracked file in this private runtime directory.
Do not commit live ledgers, message history, credentials, or task databases.
