# ADR 0012 – Enterprise infrastructure and persistence boundaries

**Decision for Phase 7 local integration.** Keep the synthetic CLI and the
[Phase 6 release block](../enterprise-deployment-readiness.md). Build a separate
local browser-login test client using Keycloak, synthetic authorities and
OfflineScript. No live enterprise transport, shared accounts or production data.

## Boundaries

* PostgreSQL owns operational state outside replaceable Neo4j generations.
  Use synchronous SQLAlchemy Core, Psycopg 3 and reviewed Alembic revisions.
  Bootstrap provisions login roles. Only the migrator changes application DDL.
  Give each runtime service the minimum operations on its own objects.
  Keycloak owns a separate database. Never read its tables from GraphRAG.
* Neo4j supplies evidence. The controller must verify generation identity,
  exclusive ownership, drain and sealing at the resource boundary (ADR 0008).
  Never hold a PostgreSQL transaction across a graph call or user interaction.
  Record intent before effects and reconcile unknown results before retry.
  A database name or stored UUID cannot prove physical continuity.
* Authenticate through IdentityProvider. Identity management and HR verify
  account and employee bindings. AuthoritySource verifies mandates independently
  of the graph. Retain all ADR 0005–0007 rechecks and the original question clock.
  Refuse on unavailable evidence. No fallback to a local principal or reader.

## Audit prerequisite for WP7.3

Move the minimum durable reservation and completion work from WP7.5 into
WP7.3 **before connecting any persistent mutation**. Keep the concrete offline
recorder and controller working throughout. A memory mirror, asynchronous
best-effort writes or a successful SQL commit alone cannot satisfy ADR 0009.

1. Run the same admission and correlation cases against both backends.
   Reserve capacity durably before sensitive work, including nested operations.
   Preserve closed C3 fields, immutable configuration and policy revisions,
   unique logical attempt IDs, restricted inspection and loss accounting.
2. Commit selector changes and their final audit outcomes in the same SQL
   transaction. On lost acknowledgement reconcile by attempt ID and revision.
   Never report rollback from an exception alone. Preserve unfinished external
   effects as unknown until reconciled. Never silently fall back to memory.
3. At saturation deny ordinary work before effects. Preserve withdrawal, reset,
   close, reconciliation, blocked release, cleanup and quarantine without
   requiring a new slot. Account for loss. If the store is down, block reads
   and never acknowledge a withdrawal that could not be persisted.
4. Keep external I/O outside control locks. Preserve offline nonblocking
   completion and recheck freshness after blocking work before disclosure.
   Test concurrent last-slot admission, nested failure, crashes on each side
   of commit, lost acknowledgement, duplicate completion and restart.
   WP7.5 adds delivery, alarms, retention and recovery. No integrated release
   before both sets of guarantees pass.

Separate SQL and graph storage costs an extra service and recovery protocol.
It keeps revisions and audit independent of graph replacement. Revisit this
decision if the deployment cannot enforce these boundaries.
