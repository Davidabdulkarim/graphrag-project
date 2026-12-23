# ADR 0017 – Authenticated questions across a publication change

**Local decision for WP7.7.** Compose the existing enterprise controls in
a disposable, non-root browser client. Keep deployment blocked. The
[acceptance procedure](../enterprise-integration-acceptance.md) exercises
a real OIDC session, PostgreSQL, two Community stores and a deterministic
offline exchange. The project CLI and live provider configuration are unchanged.

## Roles and data flow

1. The host runner alone controls the project and volumes. The governance
   service builds, verifies and seals both generations under ADR 0013 and
   ADR 0014. It leaves A active while the client starts. Use the fixed
   dataset reference date for deterministic business records. Observation,
   activation and question checks use live UTC in the joined run.
2. The browser client has separate PostgreSQL reader and audit writer
   pools. It receives no publisher, audit inspection, delivery, migration,
   Keycloak administrator or IdP database password. Chromium receives an
   explicit minimal process environment. Keycloak and its database retain
   their existing private network.
3. Reserve the identity event before browser navigation. Bind the exact
   synthetic account to its approved employee and skill catalogue under
   ADR 0016. Load the mandates independently of graph data. The fixed C2
   text classification is specific to this known synthetic question. No
   general-purpose classification service is implied.
4. Only after authentication, attach the two sealed targets to PostgresSource.
   Its reader interface exposes generation, drain, seal and read operations.
   PublishedGraph binds the current publication at question start and
   rechecks generation and selector continuity through release. Use the
   original active time and request budgets. No user supplies a graph,
   principal, policy, classification, grant or target URI.
5. EnterpriseConversation runs one OfflineScript per question. Resolution,
   evidence projection, disclosure checks and deterministic citations use
   the existing Phase 6 engine. There is no live transport. A simulated
   unapproved destination must fail before a successful step or charge.
6. A separate process inspects the C3 journal under ADR 0015. The client
   verifies returned content in memory. The runner reports no answers,
   browser URLs, claims, credentials or raw exception messages from this
   scenario. Delivery and restart checks cover these completed records too.

## Release race

The harness temporarily wraps journal completion for one question and calls
the real implementation first. Once the prepared answer is durable and both
SQL pools are idle it signals the host. The host resumes the independent
publisher, waits for the switch to B and allows the question to continue.
No mock selection or artificial permission is introduced. The 60-second
active budget continues to run. A timeout cannot satisfy the oracle.

The final release check rejects A and clears focus. The original question
outcome stays immutable. A distinct release_blocked event carries the same
conversation, request and publication IDs. Both the standalone read and the
conversation now report PUBLICATION when the pinned binding was invalidated.
Resource limits take precedence and other authority failures retain AUTHORITY.
Re-reading the selector just to classify the failure could misreport a later
state. Only a fresh question may use B.

## Limits

Community uses a privileged database account in a disposable project.
A Python interface and read-only server mode do not establish per-account
Neo4j privileges. Keycloak HTTP, the intercepted redirect, generated secrets,
synthetic grants and internal networks assume a trusted local Docker engine.
The Python socket guard observes application connections. It cannot attest
all native library or subprocess traffic. Internal networks, a closed offline
exchange, absent provider credentials and the separate inspection process
are complementary controls. The local run does not approve any real data
or replace independent V5, deployment V6 or licensed isolation testing.
