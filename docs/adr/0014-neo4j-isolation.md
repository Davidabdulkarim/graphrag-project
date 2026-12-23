# ADR 0014 – Neo4j editions, physical isolation and licensing

**Local decision for WP7.4.** Use two disposable Community 5.26.34 instances
with different /data volumes, passwords and fixed direct Bolt endpoints.
Keep the existing single-instance development and Neo4j integration files
unchanged. This additional check is opt-in because it runs both servers,
PostgreSQL and several database restarts. No host ports, Docker socket,
external model calls or production credentials are required.

## Division of responsibility

The host runner exclusively controls the Compose project. It accepts a
fixed sequence of barriers from the test process. No graph name, path,
credential, volume or command comes from a chat request. The test process
alone combines synthetic service credentials. Never deploy this arrangement.

PostgreSQL owns the selection and evidence described in ADR 0013. A registered
target refers to one store. Map the full database store ID returned by
`db.info()` to a stable UUID for the publication contract and compare the
full ID again on graph transactions. Database name, service name and user
credentials cannot prove identity. The ID check detects a different store.
Cloning a volume can preserve its identifiers. A trusted deployment still
needs an independent generation registry and protection against replacement.

Close the writer and check for outstanding transactions. Recreate only that
server in database read-only mode on the same volume. Require the registered
identity, reported mode, a specific write refusal and successful full
verification before activation. The pinned Community version reports
`Neo.ClientError.General.WriteOnReadOnlyAccessDatabase` for the write probe.
See the [Neo4j error catalog](https://neo4j.com/docs/status-codes/current/errors/all-errors/).
A stale selection or failed resource check
invalidates a question. Preserve the active selection until explicit withdrawal
or replacement. Never silently switch to another graph on failure.

A deployment operator can change server configuration. Community has no
per-user role isolation. A read-only default database leaves the system
database writable. Test adapter restrictions and read routing cannot prove
DR05 or irreversible sealing. The harness stays outside the application
package and cannot enable the enterprise CLI.

## Production decision deferred

Prefer evaluating self-managed Enterprise first for control of generation
lifecycle. Compare AuraDB Business Critical on identical acceptance cases.
A multi-database server shares administration and resources. Evaluate the
effect of instance-level restore before accepting shared infrastructure.

Use [Community](https://neo4j.com/legal-terms/) for local Docker tests.
The [Desktop agreement](https://neo4j.com/legal-terms/desktop-license/)
covers individual internal development under its terms. It supplies no
assumed entitlement for shared CI or a standalone Enterprise container.
Check the [applicable evaluation agreement](https://neo4j.com/legal-terms/software-eval-agreement/)
or commercial order against the exact intended use and duration first.
Do not start a trial, set license acceptance flags or provision paid services
from a test runner. Record V6 evidence separately for the selected edition.
