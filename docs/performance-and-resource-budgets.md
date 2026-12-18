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
| Enterprise read or schema check | 3 managed callbacks per logical operation | Terminal refusal before extra work. Resource tests |
| Journal lifetime | Constructor capacity in permanently claimed slots | Refuse admission, account for loss, preserve withdrawal and cleanup. Audit tests |
| Controlled import | 500 records per batch by default | Batch size controls transfer. Preparation and reconciliation retain dataset-scale state. Ingestion tests |

Clarification replies pass the question or ID byte check before classification.
Follow-up authorization uses the same question budget. Checking an employee
or project costs one resolution. Checking a department costs one retrieval
and supplies no evidence for the answer.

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

## Offline measurement protocol

Run `python -B scripts/benchmark_resources.py --output run.json` in the
development environment three times with distinct output paths. The harness
uses test adapters, no live services. Replay deliberately loses the first
batch acknowledgement. The corresponding ingestion failure logs are expected.
Use a fresh single-threaded process for each run with Python allocation
tracing disabled. The harness refuses a pre-existing tracemalloc session
to preserve its data and exclude earlier allocations from the peak.
Keep the environment and workload fixed.
Record the commit and check for local changes before comparing runs.

B01 constructs identity, request context and a small authority fixture.
B02 varies current projects. B03–B06 exercise all 13 operations using
50, 500 or 5000 generated identifiers for scaling and 999/1000/1001 for
search boundaries. Fixed-shape reads vary the directory only. Setup includes
session and schema verification. A separate probe counts data statements,
rows consumed, callbacks, snapshots and physical generation checks.
B07 checks a bound session. B08–B09 run an initial question, follow-up and
revoked follow-up. B10 fills a journal and rejects one additional operation.
B11–B12 use the governed fixture (seed 92, 50 configured employees) for
build with reconciliation, replay, and activation through rollback. The
in-memory adapter uses linear membership checks, so these timings cannot
predict real database throughput.

Use five warmups, then 30 timed operations (five for B11–B12). Exclude
fixture creation and cyclic garbage collection of prior mock sessions from
the measured interval. Keep reference counting enabled. Trace one additional
fresh operation separately. Peak bytes exclude pre-existing fixtures.
The observed pilot p95 for 5000 assignments exceeded 380 ms with cyclic
collection of previous fixtures. Do not mix those pilot runs with this series.

## Baseline

Runtime 5699821 measured at documentation commit 476929b on Windows
10.0.26300, Python 3.11.9, neo4j 6.4.1, pydantic 2.14.4, pytest 8.4.2,
PyYAML 6.0.4 and Faker 39.1.0. Values below are medians of three independent
runs for each statistic. The maximum run exceeded the initial investigation
threshold relative to the median run in 6 median, 13 p95 and 0 allocation
comparisons. Retain the thresholds for investigation, compare the three-run
medians and confirm outliers with a repeat before drawing conclusions.

| Scenario | Median µs | p95 µs | Peak bytes | Statements / rows / checks |
| --- | ---: | ---: | ---: | ---: |
| B01.identity | 24 | 30 | 7078 | – |
| B02.authority.50 | 33 | 42 | 5546 | – |
| B02.authority.500 | 207 | 263 | 42834 | – |
| B02.authority.5000 | 2187 | 2802 | 657234 | – |
| B03.resolve_entity.50 | 269 | 529 | 11290 | 1 / 1 / 7 |
| B04.suggest_entities.50 | 620 | 767 | 31283 | 1 / 50 / 7 |
| B04.suggest_entities.999 | 5790 | 6574 | 390107 | 1 / 999 / 7 |
| B04.suggest_entities.1000 | 6180 | 7019 | 390299 | 1 / 1000 / 7 |
| B04.suggest_entities.1001 | 1063 | 1326 | 79953 | 1 / 1001 / 7 |
| B03.get_employee_projects.50 | 299 | 373 | 12444 | 2 / 2 / 7 |
| B05.get_employee_skills.50 | 581 | 718 | 35780 | 2 / 51 / 7 |
| B05.get_employee_skills.500 | 2943 | 3514 | 256804 | 2 / 501 / 7 |
| B05.get_employee_skills.5000 | 27025 | 38659 | 2490468 | 2 / 5001 / 7 |
| B03.get_employee_technologies.50 | 282 | 412 | 12602 | 2 / 2 / 7 |
| B03.get_management_chain.50 | 294 | 408 | 13294 | 3 / 3 / 7 |
| B05.get_direct_reports.50 | 643 | 714 | 39688 | 2 / 51 / 7 |
| B05.get_direct_reports.500 | 3598 | 3711 | 281998 | 2 / 501 / 7 |
| B05.get_direct_reports.5000 | 32552 | 44095 | 2935008 | 2 / 5001 / 7 |
| B03.get_employee_organization.50 | 330 | 423 | 14808 | 3 / 3 / 7 |
| B03.get_department_organization.50 | 343 | 396 | 17644 | 5 / 3 / 7 |
| B05.get_project_staffing.50 | 871 | 1030 | 45124 | 4 / 52 / 7 |
| B05.get_project_staffing.500 | 3692 | 4893 | 304942 | 4 / 502 / 7 |
| B05.get_project_staffing.5000 | 29067 | 34707 | 2934258 | 4 / 5002 / 7 |
| B05.get_project_dependencies.50 | 804 | 951 | 46758 | 3 / 51 / 7 |
| B05.get_project_dependencies.500 | 4432 | 5009 | 203730 | 3 / 501 / 7 |
| B05.get_project_dependencies.5000 | 41781 | 61970 | 2292922 | 3 / 5001 / 7 |
| B03.get_project_context.50 | 368 | 417 | 17784 | 5 / 4 / 7 |
| B06.get_recorded_skill_coverage.50 | 820 | 967 | 48888 | 3 / 52 / 7 |
| B06.get_recorded_skill_coverage.500 | 4525 | 5098 | 134764 | 3 / 502 / 7 |
| B06.get_recorded_skill_coverage.5000 | 40161 | 60181 | 1306062 | 3 / 5002 / 7 |
| B07.binding | 18 | 24 | 2638 | – |
| B08.initial | 3455 | 4104 | 118944 | – |
| B09.followup | 5557 | 8137 | 126988 | – |
| B09.revoked | 634 | 703 | 30983 | – |
| B10.audit.10 | 128 | 187 | 6660 | – |
| B10.audit.100 | 1262 | 1509 | 35116 | – |
| B10.audit.1000 | 12473 | 16408 | 320300 | – |
| B11.build.100 | 24770 | – | 1020749 | – |
| B11.build.500 | 20334 | – | 1020865 | – |
| B11.build.1000 | 19939 | – | 1020691 | – |
| B11.replay.500 | 21320 | – | 923224 | – |
| B12.rollback.500 | 21692 | – | 926832 | – |

Prioritize the full sorted collections in skills, reports and staffing and
repeated reconstruction of the current project set. Keep the existing
bounded selection for dependencies and coverage. The measurements do not
establish a safe maximum authority population or dataset size.

## Enterprise admission and selection

The fourth callback raises a sanitized access denial before checking schema
or requesting authority. A data read records one denied retrieval with
`resource_limit`. The bound session records the same reason when the denial
propagates through it, including schema exhaustion. The error cannot select
partial database recovery. Driver scheduling before the callback is outside
this counter. Local reads retain their existing retry behavior.

Skills, employee projects and technologies, staffing, direct reports and
department members, offices and projects retain at most 101 eligible items
per collection in stable ID order during selection. All rows still undergo
validation. Manager and leader membership are checked even beyond the
visible prefix. Database work, driver buffering,
name search populations and snapshot construction can still scale with
input size. Immutable current projects are reused only when no restriction
applies. No permission decision is cached across checks.

## Enterprise active time

The monotonic 60-second window starts at question entry and includes
authentication, binding, classification, cleanup and completion recording.
Only time inside the clarification reply callback is excluded. Its separate
300-second deadline and UTC authority checks remain in force. Recheck active
time after final authority verification, including after the question audit
write. Expiry at that last boundary clears focus and records a blocked
release with reason `resource_limit`. Previous requests remain charged.
The same adjusted deadline governs publication selection, session entry,
schema and data callbacks, fresh authority, each data statement, row
consumption and delivery after audit. A timeout blocks additional work
and preserves session cleanup. These cooperative checks cannot interrupt
a blocking dependency or cancel driver backoff already in progress.
Standalone published reads retain the callback limit without a chat clock.

## Final comparison

Runtime cc152dd, same environment and three-run protocol as the baseline.
All measured read probes retained the same callback, snapshot, statement,
row and generation-check counts. Each had one data callback and one snapshot.
The following table reports the original final series, including outliers.

| Scenario | Median µs | p95 µs | Peak bytes |
| --- | ---: | ---: | ---: |
| B01.identity | 24 | 34 | 7078 |
| B02.authority.50 | 11 | 14 | 3282 |
| B02.authority.500 | 11 | 12 | 3282 |
| B02.authority.5000 | 15 | 18 | 3282 |
| B03.resolve_entity.50 | 265 | 281 | 11364 |
| B04.suggest_entities.50 | 606 | 725 | 31515 |
| B04.suggest_entities.999 | 5938 | 6619 | 390975 |
| B04.suggest_entities.1000 | 5883 | 6389 | 390587 |
| B04.suggest_entities.1001 | 1166 | 1404 | 80069 |
| B03.get_employee_projects.50 | 306 | 399 | 12702 |
| B05.get_employee_skills.50 | 639 | 729 | 39284 |
| B05.get_employee_skills.500 | 3104 | 3431 | 67798 |
| B05.get_employee_skills.5000 | 26414 | 28324 | 67628 |
| B03.get_employee_technologies.50 | 284 | 313 | 12570 |
| B03.get_management_chain.50 | 285 | 342 | 13252 |
| B05.get_direct_reports.50 | 660 | 792 | 43092 |
| B05.get_direct_reports.500 | 3411 | 3909 | 139024 |
| B05.get_direct_reports.5000 | 33494 | 38564 | 1244886 |
| B03.get_employee_organization.50 | 295 | 348 | 14708 |
| B03.get_department_organization.50 | 331 | 377 | 17660 |
| B05.get_project_staffing.50 | 927 | 1317 | 48360 |
| B05.get_project_staffing.500 | 3525 | 4141 | 83350 |
| B05.get_project_staffing.5000 | 28401 | 31607 | 83292 |
| B05.get_project_dependencies.50 | 672 | 794 | 44552 |
| B05.get_project_dependencies.500 | 3576 | 4213 | 170978 |
| B05.get_project_dependencies.5000 | 34094 | 37932 | 1768244 |
| B03.get_project_context.50 | 367 | 504 | 18306 |
| B06.get_recorded_skill_coverage.50 | 826 | 1121 | 49120 |
| B06.get_recorded_skill_coverage.500 | 4381 | 5523 | 134996 |
| B06.get_recorded_skill_coverage.5000 | 39281 | 43096 | 1306078 |
| B07.binding | 18 | 20 | 2638 |
| B08.initial | 3813 | 5871 | 119007 |
| B09.followup | 4072 | 4956 | 120663 |
| B09.revoked | 621 | 734 | 32312 |
| B10.audit.10 | 135 | 143 | 6660 |
| B10.audit.100 | 1192 | 1354 | 35116 |
| B10.audit.1000 | 12738 | 15483 | 320296 |
| B11.build.100 | 19781 | – | 1020749 |
| B11.build.500 | 20402 | – | 1020807 |
| B11.build.1000 | 20141 | – | 1020807 |
| B11.replay.500 | 23388 | – | 923224 |
| B12.rollback.500 | 21496 | – | 926774 |

At 5000 generated identifiers, peak traced allocations fell by 97.3% for
employee skills, 97.2% for staffing and 57.6% for direct reports. Team
construction still scales with supervised identities. Evaluating authority
with 5000 additional current projects and no restrictions used 3282 bytes
versus 657234 before. This measures a decision on an existing snapshot.
Restricted populations still require filtering.

No median latency or allocation increase crossed its investigation threshold.
Two p95 values did. Staffing at 50 rose from 1030 to 1317 µs and the initial
question from 4104 to 5871 µs. Three additional isolated runs of the same
measurement functions yielded median p95 values of 904 and 4306 µs respectively.
Neither increase reproduced above the threshold. Retain the original values
for future comparison. These samples cannot establish a production tail bound.

The 89-entity, 484-relationship import had about 1.02 MB peak traced
allocations at each batch size. The small fixture does not distinguish all
batch splits. A separate 160-employee configuration tests actual write-count
changes and digest equality. Retain 500 as the transfer default.
See [acceptance and deployment boundaries](performance-acceptance.md).

## Review follow-up for streamed department membership

B13 adds three scenarios to the original 42. The B03 department case varies
the directory while returning one member. B13 generates the member rows
during iteration in shuffled order (seed 92). The leader has the highest ID.
Keep offices and projects fixed. Compare the same B13 harness against
runtime 395ba61 and the bounded department selector. The table shows medians
of three fresh processes per version with 30 timed operations per size and
separate allocation tracing, running B13 alone.

| Members | Median µs before / after | p95 µs before / after | Peak bytes before / after |
| ---: | ---: | ---: | ---: |
| 50 | 708 / 702 | 791 / 773 | 58,358 / 62,046 |
| 500 | 2,829 / 2,818 | 3,313 / 3,178 | 264,548 / 109,341 |
| 5,000 | 23,260 / 21,667 | 25,893 / 23,028 | 2,115,964 / 109,225 |

The small case adds heap bookkeeping. At 5000 members peak traced allocations
fell by 94.8%. Both versions consumed every member plus three other rows in
five statements with seven generation checks, one snapshot and one data
callback. These figures cover synthetic Python objects, excluding the
prepared authority snapshot, prebuilt identifiers and any live driver.
