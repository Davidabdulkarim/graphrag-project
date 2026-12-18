# WP6.8 Phase 6 security acceptance record

**WP6.8E and Phase 6 are closed for the offline scope. Enterprise activation remains blocked.**
On 2026-12-18 the owner approved all mandatory manual checks and directed
closure under [ADR 0011](adr/0011-independent-security-verification.md).
The decision covers V1–V5 within the [control matrix](security-verification.md),
including isolated Neo4j verification. It retains the deferred APIs, synthetic
trust boundaries and unresolved B02 timing variation described below.

| Revision | Evidence |
| --- | --- |
| `59994f7fdf934f78f5556ebb88270935aa2a320b` | Approved WP6.7 baseline |
| `f5eb2e605f51a4337408096652d6a42b720d6640` | WP6.8A–D, clean, tests and documentation only. V5 HOLD despite 2,678 targeted passes |
| `9a3ccb3b27c0488e20bc7d7469caa05d1a2c47ba` | Clean corrected candidate accepted by V5 |
| `feab7760560aa132847a7d5b371009eeeb9bd009` | Clean HEAD at closure review and reference for manual instructions. Only README and documentation differ from the V5 candidate |

## Scope of verification

| Controls | V1–V3 disposition within offline scope | Remaining boundary |
| --- | --- | --- |
| SV01–06 | VERIFIED for synthetic identity, purpose, decision, evidence and projection cases, including all five subjects across 13 operations | V4 VERIFIED for database selection in SV03–06. HR records (H1/H2) and operational status APIs (A1) DEFERRED |
| SV07–08 | VERIFIED for conversation ownership, expiry, history and simulated disclosure | Real authentication, processing approval and transport require V6 |
| SV09–11 | VERIFIED with adapters for account routing, binding, publication and recovery | V4 VERIFIED for isolated database cases. The committed adapter covers employee, skill and placement projections only |
| SV12–13 | VERIFIED for local audit, saturation, sanitization and configuration | Durable evidence and secret management require V6 |
| SV14–16 | VERIFIED for offline budgets, contention and entry points | Blocking services and multi-process capacity require V6 |

See [source decisions and exceptions](security-verification.md#source-decisions)
for role grants, policy defaults and deferred operations. V4 is NOT_APPLICABLE
outside the database scope above. V6 remains DEPLOYMENT_REQUIRED for every
control. Paired comparisons concern observable content and do not establish
timing independence.

## Review and corrective action

The independent reviewer ran 77 security tests on the first revision and
reproduced a P0 (SV07, SV08, SV14). The final authorization loop reused UTC
from before policy evaluation. Monotonic time still allowed work. Advancing
UTC to the exclusive end during policy evaluation after audit allowed both
a skill answer with retained focus and a second simulated provider charge
under expired approval. No provider received data.

Six implementer reproductions failed before correction, including a related
pre-query path (SV02–06) that executed two statements before denial.
[Conversation checks](../src/graphrag/conversation.py) now recheck publication,
identity and all refreshed windows after policy work, including a shortened
earlier grant. Approval uses that final instant. [Retrieval](../src/graphrag/authorization/retrieval.py)
rechecks validity after successful decisions before using them.
[Seven permanent cases](../tests/test_security_failures.py) cover skill,
shortened resolution, identity, publication and approval expiry after audit
and separate principal and authority expiry before the first business query.
Self-review traced retries, classification, release, approval, blocked audit,
focus and charging through both paths.

**V5 VERIFIED on the corrected candidate.** The separate reviewer closed
the P0 after repeating both probes. Delivery was blocked with cleared focus
and the denied provider step left 19 requests. A shortened resolution grant
blocked release, a valid control returned the skill and standalone expiry
blocked work before query or classification. No remaining blocker identified.
The reviewer observed that expiry of a shortened earlier skill grant during
an independently authorized technology lookup can allow that lookup to
finish. The next disclosure and final delivery were denied. Collective
revalidation applies at disclosure and release. It does not cancel every
independently authorized operation in flight.

Independent focused run under Python 3.11.9 passed 96 with 50 deselected.

```powershell
python -B -m pytest -q -p no:cacheprovider tests/test_security_failures.py tests/test_security_isolation.py tests/test_security_projections.py tests/test_published_retrieval.py -k 'security or deadline or expiry or valid_remaining or committed_placement or selection_change'
```

## Targeted verification

Environment on Windows 10.0.26300 used Python 3.11.9, pytest 8.4.2,
Neo4j driver 6.4.1, Pydantic 2.14.4, PyYAML 6.0.4 and Faker 39.1.0.
The selections overlap. Counts are per execution.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live" tests/test_resource_budgets.py tests/test_resource_benchmarks.py tests/test_graph_retriever.py `
  tests/test_authorization.py tests/test_reporting_scope.py tests/test_published_retrieval.py `
  tests/test_enterprise_conversation.py tests/test_governance_boundaries.py tests/test_audit.py `
  tests/test_conversation_audit.py tests/test_publication_audit.py tests/test_governed_ingestion.py `
  tests/test_qa_evidence.py tests/test_chatbot.py tests/test_chatbot_fault_tolerance.py `
  tests/test_chatbot_state_consistency.py tests/test_chatbot_adversarial.py tests/test_chatbot_scenarios.py `
  tests/integration/test_graph_retriever_neo4j.py tests/test_neo4j_integration_runner.py tests/test_security_projections.py `
  tests/test_security_failures.py tests/test_security_isolation.py tests/test_identity.py `
  tests/test_cli.py tests/test_database.py tests/test_config.py `
  tests/test_llm_adapters.py tests/test_chatbot_diagnostics.py tests/test_constraints.py `
  tests/test_publication.py tests/test_retrieval_validation.py tests/test_entity_resolution.py `
  tests/test_qa_tools.py
```

The corrected candidate had 2,685 passes, 0 failures, 4 skips (POSIX
SIGTERM cancellation on Windows), 98 live cases deselected in this
selection. No live service or full regression was run by the implementer.

## Resource comparison

Follow the [measurement protocol](performance-and-resource-budgets.md#offline-measurement-protocol)
with seed 92. Run `python -B scripts/benchmark_resources.py --output run.json`
three times per clean revision with distinct filenames. The replay case
intentionally reports ingestion failures after lost acknowledgements.
Each cell shows baseline then corrected candidate, using the median of the
three per-process statistics. Times are in milliseconds, peak traced memory
in bytes. Use unrounded values to investigate increases above 15% for
median, 25% for p95 and 20% for peak. Maxima describe individual runs and
have no gate. These are synthetic offline measurements. B11 and B12
use five timed samples per process and omit p95. The other 40 scenarios
use 30 timed samples each.

| Scenario | Median | p95 | Maximum | Peak |
| --- | ---: | ---: | ---: | ---: |
| B01.identity | 0.0244 / 0.0236 | 0.0346 / 0.0293 | 0.0404 / 0.0376 | 7078 / 7078 |
| B02.authority.50 | 0.0103 / 0.0097 | 0.0231 / 0.0144 | 0.0381 / 0.0227 | 3282 / 3282 |
| B02.authority.500 | 0.0097 / 0.0109 | 0.0108 / 0.0184 | 0.0116 / 0.0304 | 3282 / 3282 |
| B02.authority.5000 | 0.0160 / 0.0147 | 0.0290 / 0.0247 | 0.0426 / 0.0274 | 3282 / 3282 |
| B03.resolve_entity.50 | 0.2602 / 0.2605 | 0.4479 / 0.2919 | 0.4768 / 0.4500 | 11132 / 11306 |
| B04.suggest_entities.50 | 0.5720 / 0.6228 | 0.7424 / 0.7983 | 1.2857 / 0.9003 | 31631 / 31863 |
| B04.suggest_entities.999 | 6.1993 / 5.8007 | 9.1858 / 6.9119 | 9.6495 / 8.4100 | 390801 / 390453 |
| B04.suggest_entities.1000 | 6.1939 / 5.9957 | 8.0670 / 7.0038 | 10.8207 / 7.2904 | 390645 / 390587 |
| B04.suggest_entities.1001 | 1.1588 / 1.0954 | 1.7701 / 1.3804 | 2.0006 / 1.6466 | 80011 / 80127 |
| B03.get_employee_projects.50 | 0.4791 / 0.3012 | 0.6668 / 0.4987 | 0.8305 / 0.6333 | 12702 / 12876 |
| B05.get_employee_skills.50 | 0.6439 / 0.6122 | 0.8133 / 0.6804 | 1.4385 / 0.7318 | 39748 / 39632 |
| B05.get_employee_skills.500 | 3.0706 / 3.0633 | 4.1683 / 3.4563 | 4.6879 / 3.7868 | 67798 / 67798 |
| B05.get_employee_skills.5000 | 27.6791 / 26.8388 | 49.9234 / 30.0832 | 53.7389 / 32.0640 | 67686 / 67744 |
| B03.get_employee_technologies.50 | 0.2952 / 0.3056 | 0.5938 / 0.4184 | 0.7103 / 0.4540 | 12744 / 12918 |
| B03.get_management_chain.50 | 0.2890 / 0.3010 | 0.4570 / 0.4028 | 0.7611 / 0.4669 | 13310 / 13310 |
| B05.get_direct_reports.50 | 0.6718 / 0.7324 | 0.8589 / 0.8002 | 0.9284 / 0.8074 | 42976 / 43092 |
| B05.get_direct_reports.500 | 3.6329 / 3.8606 | 6.3527 / 4.5107 | 6.6226 / 4.8259 | 138966 / 139256 |
| B05.get_direct_reports.5000 | 34.2398 / 32.0188 | 47.7832 / 35.9469 | 57.9911 / 37.5692 | 1244828 / 1244886 |
| B03.get_employee_organization.50 | 0.3327 / 0.3138 | 0.4210 / 0.6301 | 0.6120 / 0.7420 | 14650 / 14766 |
| B03.get_department_organization.50 | 0.3459 / 0.3750 | 0.5282 / 0.4500 | 0.7842 / 0.5637 | 17736 / 17736 |
| B05.get_project_staffing.50 | 0.8246 / 0.8363 | 1.2773 / 0.9393 | 1.3240 / 1.0290 | 48360 / 48418 |
| B05.get_project_staffing.500 | 3.4358 / 3.4874 | 7.0034 / 4.4676 | 7.5162 / 4.5330 | 83346 / 83350 |
| B05.get_project_staffing.5000 | 29.5218 / 28.8551 | 39.4935 / 32.1150 | 40.6050 / 34.3566 | 83292 / 83408 |
| B05.get_project_dependencies.50 | 0.7174 / 0.6733 | 1.1093 / 0.8644 | 1.1986 / 0.8913 | 44726 / 44610 |
| B05.get_project_dependencies.500 | 3.6136 / 3.7691 | 4.7042 / 4.3012 | 4.8195 / 4.6458 | 170920 / 170804 |
| B05.get_project_dependencies.5000 | 34.6009 / 38.2313 | 42.2266 / 52.6941 | 53.2360 / 55.7898 | 1768302 / 1768360 |
| B03.get_project_context.50 | 0.3491 / 0.3832 | 0.4504 / 0.4156 | 0.4803 / 0.5396 | 18016 / 17900 |
| B06.get_recorded_skill_coverage.50 | 0.8642 / 0.9261 | 1.8028 / 1.5493 | 1.8537 / 1.6467 | 49178 / 49236 |
| B06.get_recorded_skill_coverage.500 | 5.8717 / 4.6364 | 8.7918 / 7.3577 | 9.6901 / 8.5577 | 134938 / 134938 |
| B06.get_recorded_skill_coverage.5000 | 40.7055 / 42.3556 | 49.9828 / 65.2372 | 49.9887 / 67.2140 | 1306252 / 1306368 |
| B07.binding | 0.0203 / 0.0200 | 0.1097 / 0.0214 | 0.1138 / 0.0259 | 2580 / 2464 |
| B08.initial | 3.5922 / 3.5981 | 8.3938 / 4.2676 | 8.5241 / 4.6870 | 120067 / 119722 |
| B09.followup | 5.0819 / 4.2245 | 7.2330 / 5.9115 | 7.4499 / 6.0089 | 122921 / 122979 |
| B09.revoked | 0.6474 / 0.6136 | 1.1325 / 0.7435 | 1.3733 / 0.7929 | 32526 / 33686 |
| B10.audit.10 | 0.1244 / 0.1393 | 0.1377 / 0.1504 | 0.1382 / 0.1656 | 6660 / 6660 |
| B10.audit.100 | 1.2960 / 1.1894 | 2.6611 / 1.3163 | 2.8227 / 1.3830 | 35116 / 35116 |
| B10.audit.1000 | 12.4156 / 12.9078 | 13.3287 / 13.3720 | 22.4208 / 15.1329 | 320288 / 320300 |
| B11.build.100 | 20.3325 / 21.5171 | N/A | 23.2798 / 23.8411 | 1020749 / 1020807 |
| B11.build.500 | 20.6896 / 21.4565 | N/A | 29.1746 / 21.7481 | 1020749 / 1020807 |
| B11.build.1000 | 20.8228 / 21.9461 | N/A | 27.9869 / 22.4381 | 1020749 / 1020807 |
| B11.replay.500 | 21.0991 / 21.8857 | N/A | 24.7304 / 22.7345 | 923224 / 923224 |
| B12.rollback.500 | 19.8170 / 19.7948 | N/A | 23.6524 / 21.4252 | 926832 / 926890 |
| B13.department_members.50 | 0.7518 / 0.6764 | 1.5013 / 0.8812 | 1.5334 / 0.9712 | 61872 / 61582 |
| B13.department_members.500 | 2.9634 / 2.8439 | 5.1678 / 3.2342 | 5.8987 / 3.7423 | 109341 / 109341 |
| B13.department_members.5000 | 23.6420 / 21.7408 | 43.8835 / 24.8155 | 45.7531 / 26.6880 | 109747 / 109515 |

No median or peak crossed its investigation threshold. Instrumented
standalone read counts for statements, rows, snapshots, callbacks and
generation checks matched. Conversation timings include an extra publication
check after policy work when facts exist. Standalone counters do not measure
that check.

Three p95 increases prompted three fresh processes restricted to those
scenarios, using the same `scenarios()` preparations and `measure` sample
counts. Results below are in microseconds.

| Scenario | Baseline p95 | Initial change | Repeat p95 values | Repeat median change |
| --- | ---: | ---: | --- | ---: |
| B02.authority.500 | 10.8 | +70.4% | 17.7, 23.1, 16.6 | +63.9% |
| B03.get_employee_organization.50 | 421 | +49.7% | 339.1, 351.8, 541 | −16.4% |
| B06.get_recorded_skill_coverage.5000 | 49982.8 | +30.5% | 43473.3, 70400.2, 60165.1 | +20.4% |

Only B02 remained above threshold by the three-process median. Its timed
path calls the unchanged policy directly through `auth.decide`. Neither
modified production path runs there. Baseline process p95 values were
10.8, 33.0 and 10.5 microseconds. The increase is reproducible against the
baseline median, with substantial run variation and no demonstrated cause
in the delta. Retain this uncertainty for controlled V6
measurement. No authorization check was relaxed.

## Manual acceptance and reproduction

The owner reported the following final results and approved both Neo4j
cleanup checks. Each row describes a separate execution.

| Run | Status | Passed | Skipped | Deselected | Duration | Cleanup |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| Full offline regression | VERIFIED | 2,898 | 6 | 101 | 78.64 s | N/A |
| V4 constrained | VERIFIED | 95 | — | — | 57.44 s | Passed |
| V4 unconstrained | VERIFIED | 14 | — | — | 10.09 s | Passed |

The owner supplied summary counts without raw logs, per-run SHA, environment,
warning details or skip reasons. Dashes indicate unreported counts. Optional
profiling was outside the mandatory checks and no result was supplied.

At closure, local pytest collection alone selected 2,902 offline cases,
87 constrained and 14 unconstrained. The reported offline total including
skips was 2,904 and the constrained run reported 95 passes. The cause of
these differences is undetermined. The decision relies on the owner's
approved runs. Exact case correspondence would require the original
collection lists and run metadata. No aggregate coverage count is inferred.

Run from a clean checkout of the candidate or its documentation-only
successor. Confirm the full SHA and a clean working tree. For a successor
verify that only documentation differs. Record environment, command, status,
passed, failed, skipped, deselected, warnings, cleanup result and evidence
reference separately for each run. Investigate every unexpected skip or
warning and repeat affected suites after a fix. Keep raw logs with the
authorized operator and include only sanitized results here.

```powershell
git rev-parse HEAD
git status --short
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live"
.\.venv\Scripts\python.exe scripts/run_neo4j_integration.py
.\.venv\Scripts\python.exe scripts/run_neo4j_integration.py --mode unconstrained
# Optional profiling
.\.venv\Scripts\python.exe scripts/run_neo4j_integration.py --retrieval --profile
```

Use the [isolated harness](neo4j-ingestion.md#testing) with synthetic data.
Never point these runs at an existing business database. A passing harness
cannot establish production privileges or physical generation isolation.
Keep [DR01–DR13](enterprise-deployment-readiness.md) open until separately
evidenced. Record any follow-up code change on a new pinned candidate.
