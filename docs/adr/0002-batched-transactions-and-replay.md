# ADR 0002: Batch transactions and replay

**Status:** Accepted

## Context

The dataset contains nodes and directed relationships that reference those nodes. The importer must detect input errors before writing records and report progress if a later database operation fails.

## Alternatives

- **One dataset-wide transaction.** This would make dataset writes atomic and place all writes in the same transaction.
- **Batches with a durable checkpoint.** This could resume from a recorded position and would require persisted progress tied to the exact input.
- **Managed batches with full-input replay.** Each batch commits independently, and recovery reruns the same input after the failure is resolved.

## Decision

Revalidate and serialize the complete dataset before starting data writes. Write nodes first, then relationships, in bounded type batches using Neo4j managed transactions. Update confirmed progress after each successful `execute_write()` return. On failure, replay the complete input after correcting the cause. The CLI creates and verifies constraints separately before ingestion preflight.

## Consequences

- Bounded batches limit the number of records written per transaction, at the cost of dataset-wide atomicity.
- Earlier batches can remain committed after a later failure. Constraints created during setup can also remain.
- A failed managed write can leave its commit outcome unknown. Confirmed counts exclude that batch, and retry counters can understate actual creations.
- Sequential replay reuses matching identities. Replay runs from the start because the importer stores no checkpoint.

Repository evidence includes the [dataset orchestrator](../../src/graphrag/ingestion.py), [CLI end-to-end tests](../../tests/integration/test_import_synthetic_cli_neo4j.py), and commits `8a58810`, `4f16de7`, and `1a2c047`.
