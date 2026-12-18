# Neo4j graph retrieval

The synchronous Python API serves the local portfolio application from a completed Dataset 1 import. Call retrieval while ingestion is idle. Earlier batches can remain committed after a failed import, and records omitted from a later import can remain stored. A successful read does not certify graph completeness. [Ingestion replay and property ownership](neo4j-ingestion.md#failure-replay-and-property-ownership)

## Authorized Python retrieval

The functions below remain local, unfiltered reads. Trusted application integrations use
`graphrag.authorization.AuthorizedGraphRetriever` with an enterprise context, an approved
purpose, a read-only authority source and an aware UTC clock. See [ADR 0006](adr/0006-information-authorization.md).
The reader verifies the mapped entity uniqueness constraints using read-only schema access
before authority lookup or graph-data reads. Missing or mismatched constraints fail closed.
Provision them separately with `initialize_constraints`; do not grant the application DDL
privileges.

```python
from datetime import UTC, datetime
from graphrag.authorization import AccessPurpose, AuthorizedGraphRetriever, PublishedGraph

graph = PublishedGraph(controller, namespace=trusted_namespace, schema_version="1.0", audit=audit)
binding = graph.bind(clock=lambda: datetime.now(UTC), request_id=context.request_id)
with binding.session() as session:
    reader = AuthorizedGraphRetriever(
        session, context=context, source=authority_source, purpose=AccessPurpose.DELIVERY,
    )
    result = reader.get_project_staffing("PRJ-000001")
roster = result.value.assignments
```

Supply the [integration's audit recorder](audit-and-configuration.md#establish-a-governed-integration).
Use one binding per question. Open all sessions through that binding and discard results if
any check or session exit fails. A failed publication check permanently invalidates that binding.
After [recovery](database-governance-operations.md#decide-whether-reads-can-continue), start a new
question with a fresh binding. A raw session is rejected. The binding supplies the reader clock.
Configure the expected namespace independently and require every `AuthorizationFacts.namespace`
to match. Supply `graph=graph` to `EnterpriseConversation` for question-level reauthorization,
evidence expiry and disclosure checks. A standalone result grants no right to later disclosure.

All thirteen operations retain their business
arguments. Results contain a scoped `value` and independently authorized `summaries`.
Staffing, project context, reporting paths and skill matches use narrower projections.
Treat absent values as unavailable within this view. A denied operation or unavailable
anchor raises `AccessDenied`. Do not retry through the local functions. This interface
has no built-in authentication or production authority source. The offline enterprise
conversation uses this path. The local CLI remains separate.
Constraint verification occurs when a reader is constructed, so reuse the reader for
operations that share a session rather than rebuilding it for each operation. The database
role used by enterprise reads must not be able to drop the verified constraints.

## Python API

```python
from graphrag.graph_retriever import (
    get_department_organization,
    get_direct_reports,
    get_employee_organization,
    get_employee_projects,
    get_employee_skills,
    get_employee_technologies,
    get_management_chain,
    get_project_context,
    get_project_dependencies,
    get_project_staffing,
    get_recorded_skill_coverage,
)

# Open the driver and its database-specific session in the calling application.
projects = get_employee_projects(session, "EMP-000002")
skills = get_employee_skills(session, "EMP-000002")
technologies = get_employee_technologies(session, "EMP-000002")
staffing = get_project_staffing(session, "PRJ-000001")
dependencies = get_project_dependencies(session, "PRJ-000001")
context = get_project_context(session, "PRJ-000001")
chain = get_management_chain(session, "EMP-000002")
reports = get_direct_reports(session, "EMP-000002")
organization = get_employee_organization(session, "EMP-000002")
department = get_department_organization(session, "DEP-000001")
coverage = get_recorded_skill_coverage(session, "PRJ-000001")
```

IDs are exact nonempty strings with a maximum length of 7,680 UTF-8 bytes. Lookup preserves case, whitespace, and Unicode spelling. An invalid input raises `ValueError` before any database work. Results are immutable Python dataclasses and tuples. The `lookup` field distinguishes `found`, `not_found`, `ambiguous_anchor`, and `malformed_anchor`. Successful lookups return explicitly projected business IDs and display fields with typed edge evidence. Assignment dates are Python `date` values.

| Operation | Evidence and result semantics |
|---|---|
| Employee projects | Outgoing `WORKS_ON` assignments with project name and status, role, allocation, and dates. Cancelled projects remain visible. Use project staffing for separately recorded management evidence. |
| Employee skills | Outgoing `HAS_SKILL` evidence with skill name, category, recorded proficiency, and years of experience. Project requirements are available through recorded skill coverage. |
| Employee technologies | Outgoing `HAS_EXPERIENCE_WITH` evidence with technology name, category, and recorded years of experience. Project usage and skill associations are separate graph facts. |
| Project staffing | Incoming `OWNS`, `MANAGES`, and `WORKS_ON`. The manager can also have one assignment. Ownership and management are returned only when unambiguous. Invalid or ambiguous assignments are omitted and reported. Assignments from cancelled projects remain visible with the project status. |
| Project dependencies | Outgoing `DEPENDS_ON` gives immediate prerequisites. Incoming `DEPENDS_ON` gives immediate dependents. Evidence always points from the dependent to its prerequisite. Empty directions are valid. A self-loop is omitted with one `invalid_dependency_edge` per lookup. Reciprocal links appear in both directions. |
| Project context | Project description, priority and dates, incoming `OWNS`, and outgoing `DELIVERED_FOR`, `USES_TECHNOLOGY`, and `REQUIRES_SKILL`. Returns the recorded technologies and required proficiency for each skill. Zero or multiple distinct clients are valid. |
| Management chain | Outgoing `REPORTS_TO` hops in traversal order. The result carries the unambiguous prefix. Its termination reason distinguishes reaching the CEO, a CEO reporting to someone, a missing or ambiguous manager, a malformed manager, an ambiguous identity, a cycle, and the depth limit. |
| Direct reports | Incoming `REPORTS_TO` edges to an employee, one hop deep. A report must have exactly one edge to the requested manager and zero edges to a different manager. Self-reports and employees titled `CEO` are omitted with `invalid_reporting_edge`, consistent with Management Chain. An employee with zero reports can return a clean empty result. |
| Employee organization | Outgoing `WORKS_IN` and `BASED_AT` edges. The recorded department and base office are assessed independently and returned when each has one usable endpoint and one edge. |
| Department organization | Incoming `LEADS` and `WORKS_IN`, and outgoing `LOCATED_AT` and `OWNS`. The result includes a leader, members, offices, and owned projects, including cancelled projects. Offices can be shared. A member must have one recorded department, and an owned project must have one recorded owner. |
| Recorded skill coverage | Paired `REQUIRES_SKILL` and `HAS_SKILL` evidence for each required skill of a qualifying active employee. Proficiency order is beginner, intermediate, advanced, expert. The result represents recorded skill coverage. Suitability and staffing availability require other evidence. |

Staffing and skill coverage return issue summaries ordered by issue code. Counts reflect detected issue occurrences in the assessed records or groups. A duplicate edge group is reported as ambiguous evidence without choosing one of its properties. Endpoints with unexpected labels, invalid IDs, or non-unique business identities cannot support a returned fact. Distinct stored nodes never contribute combined evidence under a shared business ID.

Each retrieval result also exposes `rejected_collections`, an immutable set of result field names whose evidence was withheld by validation. A field can appear in the set while still containing usable records. For example, an invalid technology can mark `technologies` in Project Context while valid clients, requirements, and technologies remain available and their truncation flags remain false. Multiple rejections in one field produce one set entry. Issue counts retain their original meaning. Missing records, an anchor lookup failure, and caps on usable records do not add entries. A rejected reporting hop is recorded under `hops`, while depth limit and missing manager retain their existing termination reasons. Unassessable requirements or candidates retain their coverage assessment. A retry computes the set from scratch within its transaction attempt.

Recorded Skill Coverage still reports diagnostics for definitively ineligible sources. It marks `candidates` only when unusable evidence could affect qualification. A source without the `Employee` label is outside the candidate population. A source with `Employee` and an additional label fails validation and can affect candidate completeness if otherwise eligible. A recognized non-active employment status, a missing required skill edge, or a valid single edge below the required proficiency independently excludes an employee. A malformed or duplicate edge establishes that an edge exists for the skill and supplies no usable proficiency for that decision.

Employee projects, skills, and technologies use the same issue summaries and validate all related endpoint groups. They retain every valid item in memory and sort by target business ID before applying the 100-item response cap. At high relationship counts, retaining those items can increase memory use, and validating and sorting them can increase latency. `truncated` indicates additional valid items. A found employee with no edges of the requested type returns an empty tuple with no issues. Recorded years of experience are finite, nonnegative floats, including zero and fractional years.

Direct Reports and the organization operations use the same issue summaries and validate all related endpoint groups. Competing manager, department, or owner edges count as `conflicting_edges` even if the competitor has an unexpected label. Absent required edges are reported as `missing_department`, `missing_base_office`, `missing_department_leader`, or `missing_department_office`. A department can have zero owned projects.

A valid `LEADS` edge remains available when the leader is absent from the validated roster. The department result records `leader_membership_mismatch` in that case, and the `leader` field still carries the leadership evidence. The membership check uses the full validated roster. When a leader falls outside the first 100 roster entries, the leader remains available with no membership issue.

These operations take exact business IDs. For employee lookups, an employee ID from successful name resolution or explicit selection can be passed directly. Department lookup takes a known department ID. The organization results expose department names and office names, cities, and countries, together with the existing employee and project display summaries.

Project Dependencies and Project Context accept a project ID from successful resolution or explicit selection. Both include projects of every recorded status. Context reports `missing_owner`, `missing_requirements`, or `missing_technologies_used` when the corresponding physical relationships are absent. Present but unusable links carry their validation diagnostics. Conflicting owners suppress the owner field.

Context preserves usable fields when description, priority, or the date pair is malformed. Each invalid group adds one `malformed_properties` issue and its values are returned as `None`. Valid dates are Python `date` values, including equal start and end dates. Employee email, project budget, and project currency are excluded from retrieval projections.

Each dependency direction and each context collection (clients, technologies, requirements) returns the first 100 usable items ordered by exact business ID. Each truncation flag reflects additional usable items in its own collection. Validation covers all related groups, including those beyond the response cutoff. Python retains at most 101 ranked items per collection, while the database still expands and groups all relevant relationships.

### Resolve an exact business ID or full name

`resolve_entity` accepts `Employee` or `Project` and requires an explicit matching mode. `match_by="id"` checks the mapped business ID in the selected label and preserves its case, whitespace, and Unicode spelling. The ID must be a nonempty string of at most 7,680 UTF-8 bytes. `match_by="full_name"` compares the complete normalized name. Employees use first name followed by last name in stored order. Projects use their stored name. The caller owns the session.

```python
from graphrag.graph_retriever import get_project_staffing, resolve_entity

resolved = resolve_entity(session, "Project", "PRJ-000001", match_by="id")
if resolved.status == "found":
    staffing = get_project_staffing(session, resolved.candidates[0].identity.business_id)
```

Both name operations use the Unicode `White_Space` property to validate input, split query and stored names into tokens, and check stored name parts for blanks. They collapse whitespace and normalize to NFC before and after case folding. Accents and punctuation are preserved, and candidates display the stored spelling. Name input must be a nonblank string of at most 512 UTF-8 bytes before normalization. Unpaired surrogates and control characters outside `White_Space`, including U+001C through U+001F, raise `ValueError` before database work. In stored names those four characters are literal. Full-name matching accepts one-character names. Exact-ID lookup uses literal spelling and its existing ID validation. [Unicode property list](https://www.unicode.org/Public/17.0.0/ucd/PropList.txt)

| Resolution status | Meaning |
|---|---|
| `found` | Exactly one usable match and no known unusable competitor. Only this status permits automatic handoff to an existing retrieval operation. |
| `not_found` | The assessed scope contains no matching reference. An unreadable name cannot establish a text match. |
| `ambiguous` | At least two usable candidates have distinct business IDs. Name collisions return choices even when one spelling matches the input literally. |
| `indeterminate` | A matching record is malformed or has a duplicate identity, and fewer than two usable candidates remain. Diagnostics explain the unusable evidence. A valid candidate alongside that evidence still requires clarification. |
| `search_limit` | The label has more than 1,000 physical rows, a stored name remains unresolved under the projection rules below, or a returned candidate would need an oversized title. The result carries no candidates or issues and `truncated` is false. Use exact-ID lookup when the business ID is known. |

### Suggest partial names

`suggest_entities(session, entity_type, text)` uses the same types and name normalization. A query needs at least two normalized non-whitespace characters. Its tokens must match a contiguous part of the stored name, starting at any token. Every query token before the last must match a whole token. The last may match a token prefix. `Ng` and `Ada N` can suggest `Ada Ng`. `da` cannot start inside `Ada`, `Ng Ada` cannot reverse the token order, and `Horizon 003` cannot skip words in `Horizon Data Initiative 003`.

```python
from graphrag.graph_retriever import suggest_entities

suggestions = suggest_entities(session, "Employee", "Ada N")
if suggestions.status == "suggestions":
    choices = [(candidate.display_name, candidate.identity) for candidate in suggestions.candidates]
    # Present choices and obtain an explicit user selection before any follow-up retrieval.
```

The immutable suggestions result has statuses `suggestions`, `not_found`, `indeterminate`, and `search_limit`. `suggestions` contains usable choices and can also carry diagnostics about unusable matches. `indeterminate` means matching evidence exists and no usable choice remains. `search_limit` follows the same row and projection rules as full-name resolution and has no candidates or issues and `truncated` is false. Even a single candidate or one with a `normalized_full_name` match basis requires explicit user selection. Application confirmation and its UI tests are outside the Python API.

Both operations return immutable candidates with a typed business identity, an employee or project summary, and a match basis of `exact_id`, `normalized_full_name`, or `token_prefix`. Name searches check the entire label before returning choices within the search limit. All nodes sharing a duplicate ID within the label are unusable, even if only one name matches. Diagnostics count a matching duplicate group once and other malformed matches per row. Full-name results sort by exact business ID. Suggestions put normalized full-name hits first and sort each group by exact business ID. An eleventh usable candidate sets `truncated`.

## Limits and failure behavior

| Limit | Behavior |
|---|---|
| 16 reporting hops | Check the boundary node for valid termination, an anomaly, or a valid continuation. Report `depth_limit` only for a valid continuation. At most 17 one-hop statements follow the anchor lookup. |
| 100 assignments or qualifying employees | Assess and count relevant issues before sorting by employee business ID and limiting the output. A 101st valid result sets `truncated`. Skill evidence is ordered by skill business ID. |
| 100 direct reports or 100 items per department collection | Assess all endpoint groups, then sort valid entries by exact business ID. A 101st valid entry sets `truncated` for direct reports or the relevant `members_truncated`, `offices_truncated`, or `projects_truncated` flag. The cap bounds response size. Validation still reads all relevant groups and retains valid items in memory before sorting and truncation. High relationship counts can increase memory use and latency. |
| 50 physical requirement edges | Missing or invalid requirements make coverage `indeterminate`. Observing a 51st edge yields `requirement_limit`. That outcome carries no requirements or candidates because the project was not fully assessed. An `assessed` result can have an empty shortlist. |
| 1,000 physical rows per name search and 10 usable candidates per result | Name operations read at most 1,001 rows of one label. The extra row signals `search_limit` before matching or diagnostics. If the scan completes within the limit, assess all matches before returning the first 10 usable candidates. |
| 1,024 Unicode code points per stored name property or employee title | The name scan measures raw stored values before normalization and returns complete strings within the limit. It flags oversized strings before Bolt hydration. The limit applies independently to each employee name part. |
| 5-second transaction timeout | The database receives a timeout for each managed transaction attempt. The caller's driver governs retries, connection acquisition, and the overall retry window. |

Each operation uses `Session.execute_read()` with a callback configured by `neo4j.unit_of_work(timeout=5.0)`. It consumes records within that callback and leaves the session and driver open for the caller. A database failure raises a sanitized `RetrievalError` without returning partial results. The operations run fixed, parameterized read statements with explicit projections. Caller and database privileges govern authorization. Managed read mode, sanitized errors, and explicit projections do not control driver logging or warnings. [Neo4j managed transactions](https://neo4j.com/docs/python-manual/current/transactions/)

The [enterprise resource contract](performance-and-resource-budgets.md#enterprise-admission-and-selection)
limits callback work separately for each schema check and data read. The
[profiling procedure](performance-acceptance.md#optional-isolated-profile)
includes scoped employee and project discovery. Plans and row counts measure
different work from the offline Python allocation benchmark.

The single name-scan statement counts all projected physical rows toward the limit. Python counts valid exact IDs across those rows, including rows with unreadable or oversized names. The server projects IDs through 7,680 code points and Python enforces the existing 7,680-byte UTF-8 limit. The scan projects exact-label membership as a Boolean and returns only valid enum values for project status. Across 1,001 rows, the worst-case projected UTF-8 string values total 43,051,008 bytes for employees and 34,859,825 bytes for projects. The corresponding compact PackStream record bounds are 43,143,100 and 34,911,877 bytes, excluding transport framing, protocol summaries, and Python object overhead.

An unreadable required name property excludes the row from text matching. When all required name properties are strings, the scan treats an oversized name as unresolved in both name modes, regardless of the other name part's text. A confirmed text match already accounts for all rows in its duplicate-ID group, so an oversized peer in that group does not trigger the limit. Other unresolved name overflow triggers `search_limit`. A matching employee whose oversized title is the only omitted value still counts as usable for ranking and truncation. Title overflow triggers the limit only when that otherwise usable candidate ranks in the first 10. Normal issue reporting and result statuses apply after these limit checks.

Neo4j Community 5.26 LTS is the supported server baseline for retrieval. The local Compose service follows the 5.26 Community patch series. Earlier Neo4j 5 minors are outside the supported baseline.

Cypher projects stored properties as their expected type or `null` before Bolt hydration. It sends actual assignment dates as strings for Python to parse. Python validates the projected values and applies the same malformed-data diagnostics, duplicate handling, and result limits.

### Chat session cleanup

The chat session passes a body exception to the driver on exit. When cleanup also fails, an interrupt or cancellation keeps precedence. For two programming errors, the cleanup error propagates with the original body error in its context. If an unexpected cleanup error follows an interrupt, trusted Python callers can inspect the cleanup error in `__context__`. Existing explicit causes and context suppression still govern what the default traceback displays. If the cleanup chain already links back to the interrupt through an explicit cause, the interrupt propagates with its original chain and the warning is the sole cleanup diagnostic. With logging disabled, callers lose that secondary diagnostic. This keeps the chain acyclic and keeps raw cleanup details out of the interrupt's serialized state.

The `graphrag.chatbot` logger emits a fixed warning when a body exception is followed by a cleanup failure. The warning contains no exception details or traceback. Operational cleanup failures stop the question before another provider call. Public operational errors carry a sanitized message without a raw exception chain.

After an eligible database error in an authorized data read, chat can return a partial answer from citable evidence already delivered in the active provider exchange. This requires a clean session exit, an established target and enough time, request budget and payload space for one terminal provider call. Chat sends a sanitized failure status for the pending tool call and renders validated evidence excerpts with a fixed disclosure. It preserves conversation focus and stops graph work. Other database failures abort the question with a sanitized diagnostic.

## Verification

Run the repository test suite with `python -m pytest`. Offline harness tests can run without opt-in. Live Neo4j tests require explicit opt-in and the [ingestion guide's test-only connection settings](neo4j-ingestion.md#testing). Use the pinned `neo4j:5.26.34-community` image for reproducible verification.

Use the runner for serial retrieval verification against a fresh database in each mode. The unconstrained fixture verifies that no constraints exist. Add `-k entity_resolution` to focus the run on exact-ID and name retrieval.

```text
python scripts/run_neo4j_integration.py --retrieval
python scripts/run_neo4j_integration.py --mode unconstrained
python scripts/run_neo4j_integration.py --profile -k "project_dependencies or project_context"
```

For manual runs against a dedicated external instance, use `python -m pytest tests/integration/test_graph_retriever_neo4j.py` with the test-only settings above. Set `GRAPHRAG_TEST_RETRIEVAL_UNCONSTRAINED=1` for the unconstrained pass on a separate fresh instance. The name-search row-limit cases require an empty Project label before seeding because they assess the entire label.

Before entity resolution was added, Python drivers 5.26.0 and 6.4.1 each reported 35 passed and 4 mode-specific skips in the constrained run on Neo4j Community 5.26.34, and 8 passed and 31 mode-specific skips in the unconstrained run. The matrix covered the completed Dataset 1 import, server-side timeout, duplicate identities, and malformed scalar and nested properties.

With the original queries, malformed scalar assignment and requirement properties raised `RetrievalError`. The 6.4.1 driver used for the comparison left failed hydration markers inside the manager and candidate projections, where the existing Python validators could reject them. The updated queries return `null` in those positions, which the live tests also verify directly.

Use `--profile` to print statement counts, rows, elapsed time, and Neo4j plan operators. For manual profiling against a disposable instance, set `GRAPHRAG_TEST_RETRIEVAL_PROFILE=1` and run pytest with `-s`.

```text
python scripts/run_neo4j_integration.py --profile -k entity_resolution
python scripts/run_neo4j_integration.py --mode unconstrained --profile -k entity_resolution
```

The live projection tests inspect returned values and flags before Python matching. Profile output measures rows and query shape. The byte bounds above are calculated from the projection.

With the bounded name projections on Neo4j Community 5.26.34 and Python driver 6.4.1, the full live retrieval suite reported 48 passed and 7 skipped in constrained mode and 11 passed and 44 skipped in unconstrained mode. Profiling showed one statement per name operation, a label scan with a limit for both name queries, and unique index seeks for constrained exact-ID lookups. The 1,000-row and 1,001-row fixtures returned their respective row counts on each name operation.

The comparison used Neo4j Community 5.26.34 and Python driver 6.4.1. Statement and row totals were identical with `PROFILE` enabled. The timing columns show median end-to-end retrieval time after two warm-ups and five paired measurements on the same fixtures, with `PROFILE` disabled. Timings include result consumption and Python validation and exclude fixture setup.

| Fixture | Statements | Rows returned | Original median | Guarded median |
|---|---:|---:|---:|---:|
| Completed Dataset 1, all three operations | 10 | 20 | 56.71 ms | 50.26 ms |
| 101 valid assignments and one malformed edge, repeated twice | 8 | 210 | 57.54 ms | 56.02 ms |
| 16-hop management chain and a separate CEO lookup | 20 | 18 | 63.21 ms | 61.26 ms |
| Two required skills and 1,000 qualifying employees plus seven excluded or malformed employee rows | 3 | 1,010 | 97.43 ms | 109.95 ms |

Both sets of constrained plans used unique index seeks for business IDs and element-ID seeks for relationship reads. The guarded plans dropped the standalone `CacheProperties` operator and retained the expansion and grouping operators. The 1,000-candidate median increased by 12.9%, below the comparison's regression threshold of an increase exceeding both 20% and 5 ms. The high-degree fixture illustrates that the 100-result cap bounds the returned shortlist while verification still reads evidence beyond the cutoff. These local measurements do not establish production latency or a ceiling on graph work.
