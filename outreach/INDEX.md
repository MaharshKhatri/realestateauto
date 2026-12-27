# Application integration map

The integration baseline is the realestateauto integrated release at `ac2e82e04e5e55dc21949ac51ae23539c8fef8e9`. Live state and installed settings must be checked on the target host.

| Owner | Boundary |
|---|---|
| `core/config.py`, `config/settings.yaml`, private overrides | The application resolves the database URL and settings. Process environment wins over dotenv. `engine.desk_state.directory()` resolves private state unless SMS_STATE_DIR is explicit. |
| `db/models.py`, `db/repository.py` | Reference the existing Contact, Lead and Property keys. The host owns identity creation, merging, stages and commercial changes. The additive migration lives in `migration.py`. |
| `engine/sms_gateway.py`, `engine/sms_transport.py` | The gateway owns consent, suppressions, reservations and final authorization. The desk records finalized receipts. Managed calls require a current, scoped application claim. |
| `engine/sender_pool.py`, `engine/outbound_authorization.py` | Resolve the selected account, enforce existing holds, record a submitted message and refuse fallback. |
| `engine/quant_pricing.py`, `engine/deal_controls.py` | Calculate supported ceilings and keep withdrawn or restricted transactions out of outreach. The application owns agreements, title, settlement and cash. |
| `events.py`, `legacy.py`, `store.py` | Normalize evidence, handle duplicate observations, preserve restrictions and review ambiguous matches. A standalone evidence database has no live delivery capability. |
| `release.py`, `control.py`, `budget.py`, `telnyx.py` | Validate sender scope, live provider status and the staged release. Reserve estimated amounts before paid operations. |
| `scheduled.py`, `dispatch.py` | One due decision per host callback. The SMS gate checks an exact provider response before creating a job. The canary command dispatches a fixed internal notice. |

See [the interface](INTERFACE.md) for external readers, [the commands](COMMANDS.md) for cutover and [the runbook](RUNBOOK.md) for operations.
