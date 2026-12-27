# Outreach engineering handoff

| Reader | Document |
|---|---|
| External team | [Boundary and interfaces](INTERFACE.md) |
| Host engineer | [Connection contracts, transactions and recovery](HOST-INTEGRATION.md) |
| Operator | [Ordered commands with expected results and aborts](COMMANDS.md) and [operating runbook](RUNBOOK.md) |
| Reviewer | [Numbered operating changes](CHANGESET.md), [acceptance evidence](ACCEPTANCE.md) and [file map, defaults and blockers](PR.md) |

The host integration starts from `fix/v837-integrated` at `ac2e82e04e5e55dc21949ac51ae23539c8fef8e9`. The final pass begins at `1c104a55499ba422bbf3c1abbb54a963c963f00f`. This pass changes only the outreach directory. A Git checkout contains neither operational evidence nor authority to send.

Use `python -m outreach` for local review and evidence, `python -m outreach.history` for snapshot coverage, `python -m outreach.load` for operating load, `python -m outreach.control` for release operations and `python -m outreach.host` for the scheduler and host journal. Only the latter two interfaces have runtime transport paths. The systemd timer invokes one bounded pass and leaves scheduling to the host.
