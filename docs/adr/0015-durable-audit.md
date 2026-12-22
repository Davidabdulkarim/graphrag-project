# ADR 0015 – Durable C3 audit and delivery

**Decision for WP7.5 local synthetic integration.** Extend [ADR 0009](0009-audit-and-configuration-governance.md)
and [ADR 0012](0012-enterprise-infrastructure.md). Keep the release block.
The default offline integration retains its bounded memory recorder. The
PostgreSQL integration chooses the durable backend explicitly and never
switches to memory on failure.

## Recording

The recorder owns event construction, correlation and closed values. The
activity writer reserves in a short transaction before each sensitive step.
It can complete that admission once. A failed final question write prevents
answer release and clears focus. The conversation remains exclusively owned
during journal I/O without holding the conversation mutex. Check freshness
again after blocking work. A completed question does not prove receipt.

Keep publication tickets under the controller in ADR 0013. In particular,
a rollback of attempt finalization must roll back both outcomes and their
delivery entries. Both journals share the same 256 permanent admissions.
This bounds storage for the fixture and serializes admission on one row.
It also lets heavy reads exhaust build capacity. Production sizing, overload
isolation and approved retention are prerequisites for sustained traffic.

## Delivery

Migration 0005_activity enqueues completed lifecycle history and attaches an
update trigger to each journal. Completion and insertion of a unique event
reference commit together. The outbox holds no second payload. Incomplete
admissions remain visible for investigation. A completed UNKNOWN is deliverable.
A duplicate ID at enqueue fails the completing transaction.

One call to deliver_one claims at most one due entry under SKIP LOCKED.
Commit the 30-second database lease before decoding the closed event and
calling the receiver. Require durable, idempotent storage keyed by event ID
and an exact UUID receipt. Conflicting duplicates require investigation.
Only the matching unexpired token can settle the entry. A failed send is due
again after one second. A crash, invalid payload or lost settlement can leave
a lease to expire. Other workers can make progress. Delivery can repeat and
arrive out of order. Use publication revisions for selector ordering.

A separate broker would still need atomic handoff from PostgreSQL. The
bounded outbox avoids another service for this exercise. The temporary file
receiver tests duplicate handling. Production needs a supervised worker,
bounded transport deadlines, backoff, poison-event escalation, a protected
independent sink and verified receipts. A compromised delivery account can
read claimed C3 events or falsely acknowledge delivery. Database ownership
can defeat local controls. V6 requires independent tamper detection and
attributed access. See the [operations procedure](../audit-and-configuration.md#durable-integration).
