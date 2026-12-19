# ADR 0009 — Audit and configuration governance

**Status** Accepted for the offline integration.

## Decision

[Operational policy](../information-policy.md) classifies audit records as C3. Only a trusted operator with explicit OPS task approval may hold the journal and inspect snapshots. The application receives a recorder bound to a single immutable pair of positive integer revisions for configuration and policy. These are assertions by the integration owner. They neither authenticate the source nor grant access. Create a new integration for a revision change.

Use the [closed event schema](../../src/graphrag/audit.py). Correlate by generated request, conversation and publication UUIDs. No stable actor identifier, prompt, provider payload, model identifier, business key, credential, URI, exception or free-form metadata enters an event. Keep existing diagnostic logs separate. A UTC start time and unique event ID identify each logical attempt. Snapshots expose completed scopes in completion order. An interrupted attempt can have an unknown outcome.

Reserve one slot before sensitive work, including any nested mandatory operation. On saturation, refuse the operation and increment a loss counter. Withdrawal, reset and close remain possible with loss accounting. Cleanup and quarantine never depend on obtaining a new slot. Record actual committed effects even if later acknowledgement fails. A failed operation does not imply database rollback. No external recorder callbacks or file I/O run under control locks.

## Consequences

The [operating guide](../audit-and-configuration.md) describes admission, incident response and [acceptance evidence](../audit-acceptance.md). Read-only activation reconciliation and recording a blocked release also remain possible at capacity. Completion uses a nonblocking queue bounded by the permanently claimed slots. Snapshot readers cannot hold up an already reserved completion.

The bounded journal has no eviction, automatic export or persistent storage. Its owner must provision capacity and handle saturation. Ordinary logging cannot enforce reservations. Disk or remote storage would require retention, tamper protection, delivery and crash recovery decisions. These remain deployment work. Python object access is a trusted integration boundary, not a privilege sandbox.
