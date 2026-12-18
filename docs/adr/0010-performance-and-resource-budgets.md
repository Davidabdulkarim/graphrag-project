# ADR 0010 – Performance and resource budgets

**Status** Accepted for WP6.7 offline integration.

## Context

ADR 0004–0009 require fresh authority, a continuous publication binding, scoped
evidence and audited disclosure. Their costs include repeated checks on retry
and immediately before release. Limiting the number of displayed records alone
does not bound database work, hydrated values or policy evaluation.

## Decision

Keep enforcement with the component owning the work. Use deterministic
[resource contracts](../performance-and-resource-budgets.md) for admission
and separate synthetic measurements for latency, allocation and scaling.
Count managed callbacks per logical enterprise read, independently for schema
verification. Stop before a fourth callback performs work. Treat exhaustion
as terminal for this operation. Preserve a single outcome for a logical read.

Never cache authority across attempts, skip release checks, or charge hidden
rows against a visible result limit. Do not truncate authority. Reject an
invalid snapshot as a whole. A new cap must address a demonstrated risk and
pass paired tests for unchanged visible results when hidden facts vary.
Keep local entry points independent of enterprise admission.

Use monotonic time for elapsed work and UTC for authority, approval and
publication validity. Cleanup and withdrawal remain possible at saturation.
Record only fixed categories and numeric measurements for synthetic workloads.
Keep benchmark results separate from the C3 audit journal.

## Consequences

Callback admission cannot bound network waits, database scans or driver
backoff. Measuring Python allocations excludes native and database memory.
A global budget manager would couple independent lifetimes and retries.
Production sizing, live provider behavior, server controls, durable audit and
independent deployment verification require separate evidence in WP6.8.
