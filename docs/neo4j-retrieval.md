# Neo4j graph retrieval

The synchronous Python API serves the local portfolio application from a completed Dataset 1 import. Call retrieval while ingestion is idle. Earlier batches can remain committed after a failed import, and records omitted from a later import can remain stored. A successful read does not certify graph completeness. [Ingestion replay and property ownership](neo4j-ingestion.md#failure-replay-and-property-ownership)

## Python API

```python
from graphrag.graph_retriever import (
    get_management_chain,
    get_project_staffing,
    get_recorded_skill_coverage,
)

# Open the driver and its database-specific session in the calling application.
staffing = get_project_staffing(session, "PRJ-000001")
chain = get_management_chain(session, "EMP-000002")
coverage = get_recorded_skill_coverage(session, "PRJ-000001")
```

IDs are exact nonempty strings with a maximum length of 7,680 UTF-8 bytes. Lookup preserves case, whitespace, and Unicode spelling. An invalid input raises `ValueError` before any database work. Results are immutable Python dataclasses and tuples. The `lookup` field distinguishes `found`, `not_found`, `ambiguous_anchor`, and `malformed_anchor`. Successful lookups return explicitly projected business IDs and display fields with typed edge evidence. Assignment dates are Python `date` values.

| Operation | Evidence and result semantics |
|---|---|
| Project staffing | Incoming `OWNS`, `MANAGES`, and `WORKS_ON`. The manager can also have one assignment. Ownership and management are returned only when unambiguous. Invalid or ambiguous assignments are omitted and reported. Assignments from cancelled projects remain visible with the project status. |
| Management chain | Outgoing `REPORTS_TO` hops in traversal order. The result carries the unambiguous prefix. Its termination reason distinguishes reaching the CEO, a CEO reporting to someone, a missing or ambiguous manager, a malformed manager, an ambiguous identity, a cycle, and the depth limit. |
| Recorded skill coverage | Paired `REQUIRES_SKILL` and `HAS_SKILL` evidence for each required skill of a qualifying active employee. Proficiency order is beginner, intermediate, advanced, expert. The result represents recorded skill coverage. Suitability and staffing availability require other evidence. |

Staffing and skill coverage return issue summaries ordered by issue code. Counts reflect detected issue occurrences in the assessed records or groups. A duplicate edge group is reported as ambiguous evidence without choosing one of its properties. Endpoints with unexpected labels, invalid IDs, or non-unique business identities cannot support a returned fact. Distinct stored nodes never contribute combined evidence under a shared business ID.

### Resolve an exact business ID

`resolve_entity` accepts `Employee` or `Project` and an explicitly selected `match_by="id"`. It checks the ID in the selected label and preserves its case, whitespace, and Unicode spelling. The ID must be a nonempty string of at most 7,680 UTF-8 bytes. The caller owns the session.

```python
from graphrag.graph_retriever import get_project_staffing, resolve_entity

resolved = resolve_entity(session, "Project", "PRJ-000001", match_by="id")
if resolved.status == "found":
    staffing = get_project_staffing(session, resolved.candidates[0].identity.business_id)
```

A `found` result contains one immutable candidate with a business identity, an employee or project summary, and an `exact_id` match basis. A `not_found` result has no candidates or issues. An `indeterminate` result has no candidates and reports whether the ID identifies duplicate records, the record has unexpected labels, or the required summary fields are malformed. Only `found` permits automatic handoff to an existing retrieval operation.

## Limits and failure behavior

| Limit | Behavior |
|---|---|
| 16 reporting hops | Check the boundary node for valid termination, an anomaly, or a valid continuation. Report `depth_limit` only for a valid continuation. At most 17 one-hop statements follow the anchor lookup. |
| 100 assignments or qualifying employees | Assess and count relevant issues before sorting by employee business ID and limiting the output. A 101st valid result sets `truncated`. Skill evidence is ordered by skill business ID. |
| 50 physical requirement edges | Missing or invalid requirements make coverage `indeterminate`. Observing a 51st edge yields `requirement_limit`. That outcome carries no requirements or candidates because the project was not fully assessed. An `assessed` result can have an empty shortlist. |
| 5-second transaction timeout | The database receives a timeout for each managed transaction attempt. The caller's driver governs retries, connection acquisition, and the overall retry window. |

Each operation uses `Session.execute_read()` with a callback configured by `neo4j.unit_of_work(timeout=5.0)`. It consumes records within that callback and leaves the session and driver open for the caller. A database failure raises a sanitized `RetrievalError` without returning partial results. The operations run fixed, parameterized read statements with explicit projections. Caller and database privileges govern authorization. Managed read mode, sanitized errors, and explicit projections do not control driver logging or warnings. Employee email and project budget are excluded from retrieval projections. [Neo4j managed transactions](https://neo4j.com/docs/python-manual/current/transactions/)

Neo4j Community 5.26 LTS is the supported server baseline for retrieval. The local Compose service follows the 5.26 Community patch series. Earlier Neo4j 5 minors are outside the supported baseline.

Cypher projects stored properties as their expected type or `null` before Bolt hydration. It sends actual assignment dates as strings for Python to parse. Python validates the projected values and applies the same malformed-data diagnostics, duplicate handling, and result limits.

## Verification

Run the repository test suite with `python -m pytest`. Offline harness tests can run without opt-in. Live Neo4j tests require explicit opt-in and the [ingestion guide's test-only connection settings](neo4j-ingestion.md#testing). Use the pinned `neo4j:5.26.34-community` image for reproducible verification.

Run `python -m pytest tests/integration/test_graph_retriever_neo4j.py` against the constrained fixture. For the duplicate-node regressions, repeat against a separate fresh disposable instance with `GRAPHRAG_TEST_RETRIEVAL_UNCONSTRAINED=1`. The unconstrained run verifies that no constraints exist and never drops a constraint. Run the tests serially on each database.

On Neo4j Community 5.26.34, Python drivers 5.26.0 and 6.4.1 each reported 35 passed and 4 mode-specific skips in the constrained run, and 8 passed and 31 mode-specific skips in the unconstrained run. The matrix covered the completed Dataset 1 import, server-side timeout, duplicate identities, and malformed scalar and nested properties.

With the original queries, malformed scalar assignment and requirement properties raised `RetrievalError`. The 6.4.1 driver used for the comparison left failed hydration markers inside the manager and candidate projections, where the existing Python validators could reject them. The updated queries return `null` in those positions, which the live tests also verify directly.

Set `GRAPHRAG_TEST_RETRIEVAL_PROFILE=1` and run pytest with `-s` to print statement counts, rows, elapsed time, and Neo4j plan operators. Profile only against disposable fixtures.

The comparison used Neo4j Community 5.26.34 and Python driver 6.4.1. Statement and row totals were identical with `PROFILE` enabled. The timing columns show median end-to-end retrieval time after two warm-ups and five paired measurements on the same fixtures, with `PROFILE` disabled. Timings include result consumption and Python validation and exclude fixture setup.

| Fixture | Statements | Rows returned | Original median | Guarded median |
|---|---:|---:|---:|---:|
| Completed Dataset 1, all three operations | 10 | 20 | 56.71 ms | 50.26 ms |
| 101 valid assignments and one malformed edge, repeated twice | 8 | 210 | 57.54 ms | 56.02 ms |
| 16-hop management chain and a separate CEO lookup | 20 | 18 | 63.21 ms | 61.26 ms |
| Two required skills and 1,000 qualifying employees plus seven excluded or malformed employee rows | 3 | 1,010 | 97.43 ms | 109.95 ms |

Both sets of constrained plans used unique index seeks for business IDs and element-ID seeks for relationship reads. The guarded plans dropped the standalone `CacheProperties` operator and retained the expansion and grouping operators. The 1,000-candidate median increased by 12.9%, below the comparison's regression threshold of an increase exceeding both 20% and 5 ms. The high-degree fixture illustrates that the 100-result cap bounds the returned shortlist while verification still reads evidence beyond the cutoff. These local measurements do not establish production latency or a ceiling on graph work.
