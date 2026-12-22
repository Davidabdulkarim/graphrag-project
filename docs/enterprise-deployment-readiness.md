# Enterprise deployment readiness register

**Release decision: blocked.** Enterprise CLI and live provider communication
remain disabled. All rows are DEPLOYMENT_REQUIRED at V6. The owners below
are accountable functions, with named approvers still to be assigned. For
each row retain a dated decision, environment and revision, result, reviewer
and protected evidence reference. Do not copy secrets, audit payloads or
business data into this register.

See the [Phase 7 verification record](phase-7-verification.md) for the scope of local checks.

| ID and owner | Current synthetic evidence | Required evidence and acceptance criterion |
| --- | --- | --- |
| DR01 Information and business owners | SV02–08 implement defaults | Record each [D01–D16 decision](authorization-acceptance.md#business-decision-register), exceptions and purpose. Owners approve all applicable grants and tests reflect the approved policy. |
| DR02 Identity management | SV01, SV07 test Chromium login, token validation and account disablement in a disposable realm | Demonstrate issuer and subject verification, account eligibility, mapping continuity and revocation. Reject invalid assertions and cross-owner reuse on the real entry point. |
| DR03 Source owners | SV02–06 exercise effective synthetic assignments, conflicts and expiry | Approve source lineage, conflict resolution, population and freshness windows. Exercise unavailable, late, conflicting and revoked grants at real integration boundaries. Confirm denial within the approved window. |
| DR04 Platform operations | SV01, SV10, SV14 use UTC, simulated elapsed time and a session clock jump check | Approve calendar, clock sources and maximum drift. Verify fail-closed handling of out-of-tolerance clocks, rollover and ambiguous local times. |
| DR05 Database administration | SV09 uses separate PostgreSQL roles and Community read-only mode | Supply a privilege matrix and observed permits and denials for schema, writer, verifier and reader accounts. Demonstrate complete verifier visibility, no reader writes or DDL and no writes to published targets. |
| DR06 Database platform | SV10 exercises distinct Community stores, drain, sealing and replacement | Verify alias-safe identity, replacement detection, read-after-write visibility, irreversible sealing and transaction drain across connections, routing changes and retries. No retired or unknown resource may become readable as current. |
| DR07 Controller infrastructure | SV11 exercises PostgreSQL selection, concurrent attempts, recovery and restart | Prove exclusive ownership, durable atomic selection and revision continuity across process loss, lost acknowledgements and competing controllers. Reconcile or quarantine every uncertain generation before reuse. |
| DR08 Information security and data owners | SV08 checks offline disclosure and restricted Python connections | Approve specific processors, models, deployments, purposes, classes and retention. Verify actual outbound bytes including native replay, denied classes, logs and endpoint changes in an authorized environment. Require no unauthorized sends. |
| DR09 Security operations | SV12 tests bounded durable journals, retry, alarms and duplicate receipts | Demonstrate durable delivery, tamper detection, loss alarms, restricted inspection, attribution, retention, deletion and recovery with approved interruption and saturation tests. |
| DR10 Platform engineering | SV13 checks local builder isolation, migration grants and diagnostics | Prove approved configuration provenance, revision ownership, least access, credential rotation and revocation. Reject unintended fallbacks and verify sanitized operational logs. |
| DR11 Performance and operations | SV14–15 exercise synthetic budgets, pool limits and contention | Agree workload, service objectives and capacity before measurement. Verify realistic populations and concurrency, authority latency, pool waits, retry backoff, server CPU and memory, driver buffering, provider latency, process memory and retention under sustained load and recovery. Meet approved objectives without loss of isolation. |
| DR12 Incident response | SV10–15 cover refusal, restart, quarantine, withdrawal and cleanup | Exercise alerts, escalation, withdrawal, quarantine, rollback and restoration with the responsible on-call functions. Demonstrate recovery within approved targets and reconcile missing or uncertain effects. |
| DR13 Release owner | V5 is a separate offline review | Require independent assessment of the actual release and environment, review DR01–12 evidence and residual risk, establish rollback authority and record an explicit release decision before enabling any enterprise path. |

A synthetic graph, benchmark improvement or successful Docker run cannot
supply owner approvals or demonstrate these operating properties. Reassess
affected evidence after provider, policy, trust boundary or deployment changes.
See the [database operating procedure](database-governance-operations.md),
[audit procedure](audit-and-configuration.md) and [resource boundaries](performance-acceptance.md).
