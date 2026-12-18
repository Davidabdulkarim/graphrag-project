# WP6.7 offline acceptance

See the [Phase 6 verification record](security-phase-6-acceptance.md) for
the reviewed candidate, final offline decision and remaining deployment work.

Use the [budget catalogue and results](performance-and-resource-budgets.md)
with [ADR 0010](adr/0010-performance-and-resource-budgets.md). The following
checks use synthetic inputs and never require production credentials.

| Control | Expected result | Permanent evidence |
| --- | --- | --- |
| A1 | Keep input, provider, evidence, work and time limits independent | [Chat](../tests/test_chatbot.py), [evidence](../tests/test_qa_evidence.py), [enterprise](../tests/test_enterprise_conversation.py) |
| B1 | Separate preparation, warmup, timed work and tracing. Refuse existing traces. Exercise all 13 operations including streamed department membership | [Harness tests](../tests/test_resource_benchmarks.py), [B01–B13](../scripts/benchmark_resources.py) |
| C1 | Three attempts per schema or logical read, fresh snapshots, one retrieval event. No authority or query work on the fourth attempt | [Admission](../tests/test_resource_budgets.py), [logical retries](../tests/test_conversation_audit.py) |
| C2 | Preserve ordering, truncation, duplicate detection and manager checks beyond the cutoff. Hidden employees consume no visible slots | [Selection](../tests/test_graph_retriever.py), [scope](../tests/test_reporting_scope.py), [authorization](../tests/test_authorization.py), [paired workloads](../tests/test_resource_budgets.py) |
| C3 | Expiry stops publication selection, retries, new statements, streaming and release. A completed retrieval retains its outcome when audit delays delivery | [Controlled clock and injected delays](../tests/test_resource_budgets.py) |
| D1 | Active timeout includes identity, provider and final journal delays. Caller wait pauses only active time. Failed second read cannot release earlier evidence on exhaustion | [Question budgets](../tests/test_resource_budgets.py), [binding](../tests/test_published_retrieval.py) |
| D2 | Concurrent reservations cannot overbook. Repeated saturation preserves events, cleanup, withdrawal and loss accounting | [Journal](../tests/test_audit.py), [publication audit](../tests/test_publication_audit.py), [saturation](../tests/test_resource_budgets.py) |
| D3 | Batch sizes 100, 500 and 1000 preserve verified content. Replay and rollback respect generation boundaries | [Batch equality](../tests/test_resource_budgets.py), [controller](../tests/test_governed_ingestion.py) |
| E1 | Report complete plan hit counts or mark missing data unavailable | [Profile aggregation and scoped discovery](../tests/integration/test_graph_retriever_neo4j.py) |

Run the new checks with `python -B -m pytest -q -p no:cacheprovider -m "not neo4j_live" tests/test_resource_budgets.py tests/test_resource_benchmarks.py tests/integration/test_graph_retriever_neo4j.py`.
Use the [offline regression command](database-governance-acceptance.md#scope-of-the-evidence)
separately. For measurement, follow the [three-run protocol](performance-and-resource-budgets.md#offline-measurement-protocol).

## Optional isolated profile

With Docker available run `python scripts/run_neo4j_integration.py --retrieval --profile`.
The constrained discovery fixture checks scoped names and staffing with
1002 employee assignments. Inspect calls, consumed rows, elapsed milliseconds,
operators and summed database hits per recognized data query. Schema checks
and server-internal work outside those plans are excluded. The profile wrapper
materializes records and adds profiling overhead. Never use these times as
ordinary request latency.

## Deployment evidence still required

Deployment verification (V6) must independently assess realistic populations, concurrent sessions,
authority service delays, pool waits, retry backoff, server CPU and memory,
driver buffering, live provider behavior, process memory and retention.
Determine service objectives and capacity on the intended deployment. Neither
offline timings nor an isolated profile establish production guarantees.
