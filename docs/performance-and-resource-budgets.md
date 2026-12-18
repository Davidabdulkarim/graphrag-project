# Performance and resource budgets

[ADR 0010](adr/0010-performance-and-resource-budgets.md) governs these limits.
Bytes for text refer to UTF-8. Limits reset at the stated ownership boundary.

| Owner and lifetime | Measurement and limit | Exhaustion and verification |
| --- | --- | --- |
| Chat instance / enterprise conversation | Up to 20 provider requests, at least 2 remaining to start a question | Refuse work, retain charges across reset. Chat and enterprise conversation tests |
| Chat question | 4 requests, 3 retrievals, 4 resolutions | Stop new work, use only existing permitted terminal paths. Chat tests |
| Chat question | 60 s active monotonic time, 300 s clarification window | Stop expired work. Clarification never pauses UTC expiry. Chat tests |
| Chat input and focus | Question and ID 2048 bytes each, name and serialized focus 512 each | Validate before use, omit excess focus. Chat tests |
| Provider exchange | 32768 request bytes, 1536 output tokens, 15 s per HTTP phase | Reject oversized requests, transport limits apply separately. Provider contract tests |
| Evidence ledger | 20 records and 4096 bytes per tool, 12288 bytes per question, 256 bytes per text field | Project within remaining capacity, disclose limitations. Evidence tests |
| Graph operation | 100 results per bounded collection, 16 management hops, 50 requirements | Scoped truncation, chain termination or assessment limit. Retrieval tests |
| Name search | 1000 scanned rows plus overflow sentinel, 10 candidates | Search limit or scoped truncation. Authorization and retrieval tests |
| Managed transaction | 5 s server timeout per attempt | Sanitized database failure. Driver waits are separate. Retrieval tests |
| Enterprise read or schema check | WP6.7 target of 3 managed callbacks per logical operation | Terminal refusal before extra work. Resource tests |
| Journal lifetime | Constructor capacity in permanently claimed slots | Refuse admission, account for loss, preserve withdrawal and cleanup. Audit tests |
| Controlled import | 500 records per batch by default | Batch size controls transfer. Preparation and reconciliation retain dataset-scale state. Ingestion tests |

## Measurement boundaries

Track physical callbacks, statements and rows separately from scoped results.
Measure authority size, binding checks, evidence delivery, journal occupancy
and lifecycle operations. Use fixed synthetic inputs and isolate setup from
timing. Compare the same workload and environment before and after changes.
Report median and nearest-rank p95 for at least 30 samples, maximum and peak
traced allocations. Measure memory separately. No wall-clock gate runs in pytest.

The initial investigation thresholds are 15% for median time, 25% for p95 and
20% for peak allocations. Repeat deviations before attributing a regression.
Deterministic contract violations always fail. See the [retrieval guide](neo4j-retrieval.md)
for physical name projection bounds and [audit operations](audit-and-configuration.md)
for saturation handling.
