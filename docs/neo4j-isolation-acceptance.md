# WP7.4 – Graph isolation acceptance

[ADR 0014](adr/0014-neo4j-isolation.md) defines the edition and trust
boundaries. Use synthetic data only. Keep DR05, DR06 and DR07 open for
deployment review. A passing Community run cannot change those statuses.

## Local check

Run `python -B scripts/run_persistence_integration.py --governance` from
the repository root with the WP7.2 prerequisites. This also runs the
PostgreSQL checks. Supply --identity to add the isolated Keycloak browser scenario.
Use a trusted local Linux Docker engine. Reserve memory for two JVMs, their
page caches, PostgreSQL and the probe. No Desktop or paid product is required.
The runner creates disposable credentials and volumes under a random project.
Never run the overlay against development data.

The host waits for a sealed-mode request, recreates just the requested
service with its original volume, waits for health and resumes the worker.
Repeat for B. Finally replace B with a fresh volume under the same server
name and password. A new volume needs one writable startup to create the
database. The worker waits until it is back in read-only mode. The former
volume is never reopened for writing. On interruption inspect the printed
project label before cleaning up. Do not mount these volumes into other
projects or restart a sealed volume for writing.

## Expected local results

* A live pending transaction or open writer prevents the transition.
  A database that permits the write probe or refuses it for an unrelated
  reason fails the run. The server must retain its database ID across restart.
* Build A and verify its exact contents before activation. Read the approved
  skill projection through PublishedGraph and AuthorizedGraphRetriever.
  A failed B schema check leaves A and revision 1 intact. Reject changed
  replay input. Verify the corrected B while A remains readable.
* Changing the selection in an open A session denies completion and
  permanently invalidates that pin. The new selection has revision 2,
  another generation and the changed skill projection. Inspect correlated
  activation successes using the audit reader.
* Replacing B under its old name must block both the existing pin and a fresh
  reader. A reader never repairs selector metadata. Explicit withdrawal by
  the controller advances to revision 3 without relying on the missing graph.

## Licensed acceptance matrix

All cells below are expected outcomes pending independent licensed execution.
Run against disposable targets under the applicable license. Test real
connections for each principal. Never share credentials or infer database
permissions from Python method availability. Separate DBMS administration
from routine schema setup. Only the PostgreSQL publisher may change selection.

| Operation | Schema service | Ingestion writer | Verifier | Retrieval reader |
| --- | --- | --- | --- | --- |
| Install or change required constraints on candidate | Allow | Deny | Deny | Deny |
| Inspect required schema | Candidate | Candidate | Candidate | Active |
| Read candidate business records | Deny | Required endpoints and reconciliation | Full | Deny |
| Create or update candidate records | Deny | Allow during owned build | Deny | Deny |
| Read active graph | Deny | Deny | Deny | Allow |
| Write or change schema on active or retired graph | Deny | Deny | Deny | Deny |
| Assign roles, change access mode or swap aliases | Deny | Deny | Deny | Deny |
| Change publication selector | Deny | Deny | Deny | Deny |

Use separate provisioning credentials to create targets and install test
fixtures. Confirm positive controls before denials. Verify denial by the
server and unchanged data with an independent observer. Timeouts, missing
resources, malformed queries and failed login do not count as denials.
Seed an unexpected node, directed edge and property independently. Require
each mismatch to fail full verification even when hidden from scoped reads.
Test stale connections after revocation, queued commits, privilege changes,
alias swaps, routed retries, restoring a clone with the same store ID and
operator attempts to reopen a retired volume. Exercise failover and recovery
with the real PostgreSQL selector. If physical continuity cannot be proven,
block access and quarantine through the operator procedure.

Record candidate SHA, database versions, deployment, license basis, role
matrix, observed permits and refusals, evidence location and named reviewer
in protected release evidence. Never record passwords or business payloads.
