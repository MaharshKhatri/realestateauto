# Claude Code routines (v6.4)

Under the lean model policy the desk no longer pays API credit for open-ended research. The nightly buyer / lead scout and the inbox
strategist ran as `scripts/autonomous_brain.py` jobs on the API. They are now prompts you run yourself in Claude Code on your own
subscription, whenever you want them. The software never starts a Claude Code session by itself.

Each routine below is read-only. It reads the repo and public web pages, writes one markdown file, and sends, releases, edits and signs
nothing. When it finishes, drop the file into `data/brain/` (git-ignored). The morning brief and the strategy memory read it from there.

How to run one: open Claude Code on the laptop in `~/realestateauto` and paste the prompt. Claude Code asks before each command it
runs. Approve only reads.

---

## 1. Nightly buyer / lead scout

Paste this:

```
Read-only research. Do not edit any tracked file, run any send / release / queue command, or contact anyone.

Read CLAUDE.md (the markets, the state send gate in config/state_profiles.yaml, the pilot policy in config/pilot_policy.yaml) and
data/brain/nightly-scout_latest.md if it exists (last run's ideas: do not repeat them unless a source changed).

Then, with web search, find what could add signed contracts for a one-person desk working from a laptop:
1. Repeat cash buyers (LLCs, not individuals) active in the last 12 months in Cincinnati, Columbus, Indianapolis, Cleveland, Akron,
   Dayton, Milwaukee and Detroit: company name, the public page that shows their activity, and a business contact published by the
   company itself. No people-search sites, no guessed e-mail patterns.
2. 2026 statute or ordinance changes for the states we mail (MI, OH, IN, TX, TN, AL, WI, MS) and the ones we block. Mark every legal
   point "attorney to confirm".
3. Free municipal open-data APIs for distress signals in those cities (code violations, tax delinquency, demolition, lis pendens).

Rank at most 7 items by expected contracts per week and effort. For each one give the source URL, what you could NOT verify and the
first concrete step. Plain text, no em-dashes.

Write the result to data/brain/nightly-scout_latest.md (create the folder if needed) and stop.
```

## 2. Inbox strategist (any time you want a second read of the waiting replies)

Paste this:

```
Read-only. Do not send, approve, reject, edit or release anything, and do not run any command that changes a file outside data/brain/.

Run: python scripts/mail_hub.py --inbox --days 2 --json
and: python scripts/mail_hub.py --approvals list

For every reply the engine did NOT answer by itself (a template or the model), give in two lines: what the agent actually said, what they
want, and whether it is urgent (a phone callback, a deadline, a counter). Then write a sharper reply draft in plain text for a human to
review. Never include a price we have not already put in writing. Never propose a FaceTime, video call or live walkthrough: only a
recorded video, or our cash buyer on the lockbox when one is on file. Flag urgent callbacks first. List nothing that needs no action.
Replace every e-mail address and phone number with <email> / <phone>.

Write the result to data/brain/inbox-strategist_latest.md and stop.
```

## 3. Weekly audit, second opinion (optional; the API audit already runs on Haiku every Sunday)

Paste this:

```
Read-only. Run: python -m engine.telemetry --summary
and: python scripts/ai_spend_report.py --days 7
and read data/brain/weekly-ceo-audit_latest.md.

Say what the Haiku audit missed or got wrong, using only those numbers. Say plainly where a denominator is under 20. Five numbered actions
for Monday, each with the metric it should move. Write it to data/brain/weekly-audit-review_latest.md and stop.
```
