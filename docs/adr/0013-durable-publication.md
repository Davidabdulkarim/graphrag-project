# ADR 0013 – Durable publication and cross-database recovery

**WP7.3 local synthetic integration.** Keep ADRs 0008, 0009 and 0012 in force.
The CLI is unchanged. The PostgreSQL role and controller run inside the trusted
integration boundary. Run the operator and reader with separate pools.

## Selection and evidence

Use one publication stream per namespace. Its schema version, synthetic seed
and approved lineage are fixed on first build. Register a target ID and
generation exactly once across streams. Preserve the digest, observation and
expiry window on replay. The synthetic input has a single combined source window.
Actual per-owner provenance and approval still require DR03.

PostgresController shares the offline build workflow. Before graph access
commit an ownership record linked to both reserved event IDs. Partial unique
indexes exclude concurrent builds and concurrent active publications within a
stream. Do graph work outside SQL transactions. Persist verification only after
writer drain, seal, full reconciliation and a freshness check. A failed
verification cannot activate. Successful and failed build finalization writes
the attempt and both audit outcomes together.

Before committing the attempt reservation, disable standalone completion of
both admissions. If acknowledgement is lost or finalization rolls back,
inspect the attempt and both original event IDs. Quarantine records its own
outcome and leaves pending admissions incomplete with unknown outcomes.

From 0004_attempt_evidence, store the verification snapshot under the build
attempt's event ID in ingestion.verification in the same transaction. The
publisher can insert and read snapshots but cannot update or delete them.
Revoking eligibility clears the build timestamp while preserving this history.
Upgrade copies only evidence still present for the matching verified owner.
A timestamp already cleared under 0003 cannot be recovered from admission
times. Such attempts retain their verified stage with unavailable evidence.

Lock the stream for selection changes, recheck the expected revision and
candidate, retire the prior publication and advance the revision in one
transaction with the final event. Withdrawal also advances the revision.
Only the latest selector event ID is kept on the stream. Retain prior attempts
in audit. The durable caller must generate a fresh UUID and retain it with
the namespace, publication ID and expected revision before calling activate.
Pass it as attempt_id to both activate and reconcile_activation. It becomes
the activation event ID at admission. A duplicate cannot reserve another
lifecycle event. Other event kinds retain internally generated IDs.
Do not grant journal reads to recover an ID. If the caller has lost its own
record, stop and escalate for authorized investigation.

Only the matching attempt at the next revision with that publication still
selected can be CONFIRMED. Without the attempt comparison two callers
competing for the same candidate could both claim success. UNCHANGED is
a point-in-time observation of the original revision and verified candidate.
An in-flight attempt can still commit. Quiesce it before considering a
separately approved retry with a new UUID. CONFLICT cannot establish
whether an older selection briefly succeeded. The offline API is unchanged.

Record deterministic validation refusals, including expiry, as denied.
A failed read of the retired source, activation candidate, quarantine
owner or reconciliation state records FAILED/DATABASE. Translate SQL
errors before validation exits, including locked reads before the first
write. After audit admission this includes acquiring the connection and
starting the change transaction for selection, withdrawal, quarantine and
invalidation after failed continuity. Keep writes and their commit outside
that classification. If the journal remains unavailable, do not claim a
completed failure. An admitted event may remain incomplete. Preserve the
separate transaction ownership of build and verification outcomes.
The storage exception retains the public PublicationError
diagnostic. It carries a distinct internal type until classification.
Classify a failed build once before finalization. Never infer rollback from
an exception after transferring journal ownership to the SQL transaction.
Preserve uncertain activation outcomes and reconcile by the original ID.

PostgresSource reads the active view and checks the registered generation
and seal around a fresh lookup. PublishedGraph still owns the question pin,
schema, clock, retry and delivery checks. A failed pin stays invalid. A
selection record alone conveys no read authority. Real generation continuity,
drain and fencing across routing changes remain WP7.4 and DR06 obligations.

## Interruption and recovery

1. Block use on unknown selection or unavailable storage. Never infer a
   selection from graph contents. A restored database requires independent
   revision and physical-resource reconciliation before enabling service.
2. Inspect interrupted() for the outstanding publication and owner event.
   It can be a live build. A timeout alone never grants takeover.
3. Stop the old writer and establish irreversible sealing and transaction
   drain at the original resource. If identity or exclusion is uncertain,
   keep the stream blocked. Escalate to the resource owner.
4. Only after confirmation, quarantine the exact ID and owner event. The
   conditional update fences stale finalization. Preserve the original events
   and record unknown commit outcome. Zero confirmed counts here mean no
   durable confirmation. They say nothing about physical rows committed.
   Never reuse this generation. Build anew on another isolated target.
5. For ordinary retryable failures follow ADR 0008 replay rules. For rollback
   rebuild retired content under a new ID with the original source deadline.

## Audit and limits

The local lifecycle journal reserves 256 permanent slots per disposable
database across all streams. Configuration and policy versions are pinned
per journal. Only the audit reader can inspect rows. The publisher invokes
restricted functions for admission and one-time completion. Reservation is
independent so an interrupted transaction can leave an unknown attempt.
Completion handed to a transaction must never be replayed as a standalone
success after rollback. Both build and verification slots precede any writer.

At capacity, deny ordinary work. Count lost events and preserve reconciliation,
quarantine and withdrawal when storage is available. If PostgreSQL is down,
do not acknowledge a change. Do not truncate or recycle the journal to restore
service. The fixed capacity is for local checks only. WP7.5 owns delivery,
retention, tamper detection and recovery. The existing offline read recorder
continues to enforce nonblocking completion and its own capacity.

The publisher is trusted to follow the controller protocol. Direct SQL by
that principal or privileged operators is outside this proof. No deployment
claim covers database compromise, backup rollback, real graph substitution,
cross-system atomicity or production credentials.
