# Integration changes

The application discovers the outreach package and tests through pyproject.toml. The existing SMS gateway checks managed job claims before its legacy queue and at the provider boundary. Unmanaged application processes retain their existing behavior. Set the managed environment only on the intended worker. Confirm exclusive sender ownership before enabling it.

The migration adds four tables in the existing application SQLite database. No legacy tables are renamed, initialized or deleted. Review-only storage stays separate. Downgrade is limited to unused tables. Real contact joins use the host repository and foreign keys. The scheduled callback accepts individually reviewed decisions. It has no polling or startup side effects.

The control CLI makes authenticated reads, checks the mailbox using TLS, records scoped permissions, enforces a monthly budget, advances the release and can submit a bounded internal canary. The callback and the canary use existing authorization logic. Historical evidence, credentials, production data, real operator configuration and deployment changes are excluded from the source tree.

Tests use the installed model metadata and compliance ledger constructors, isolated temporary databases, a fake SMTP server and a substituted provider method. They cover concurrency, lookup failures, late stops, migrations, release timing, delivery evidence and replay. The workload benchmark only measures event processing.
