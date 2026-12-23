# Phase 7 verification and acceptance record

## ADR 0011 assessment

**Phase 7 and WP7.8 accepted and closed on 2026-12-23 for synthetic
offline use under [ADR 0011](adr/0011-independent-security-verification.md).**
Enterprise activation remains blocked. The independent reviewer approved
the whole candidate. The owner accepted all eleven limitations below.
The manual results and separate logged runs cover the required checks.
The original manual run metadata remains incomplete as described below.

| Revision | Scope |
| --- | --- |
| `9a3ccb3b27c0488e20bc7d7469caa05d1a2c47ba` | Accepted Phase 6 candidate |
| `5fee3e8455cd254ae7ab92f70c67d4b588abf0ff` | Phase 7 baseline. WP7.8 started at aa59d3e |
| `d9f0f613b9667fd066e9f844df376304eb721220` | Accepted implementation. 36 commits and 69 changed files from the Phase 7 baseline |
| `eb6e55fccc7709bff7eadb9b73417599f43ca6bc` | V5 review HEAD and supplementary run revision. Only phase-7.md and phase-7-verification.md differ from the candidate |

| Gate | Decision and basis |
| --- | --- |
| V1–V3 | VERIFIED within the synthetic scope. Implementer review, deterministic tests and real local integration with injected faults |
| Manual full regression | VERIFIED by owner report, corroborated by the supplementary run |
| V4 | VERIFIED for the applicable database controls in both isolated modes |
| V5 | VERIFIED by independent review of the baseline and full delta |
| Traceability | Supplementary run evidence recorded. Original manual metadata PARTIAL |
| Residual limitations | All eleven explicitly accepted by the owner for offline use only |
| V6 | DEPLOYMENT_REQUIRED across DR01–13. Separate owner approval and release decision required |

### Independent V5 decision

A fresh session reviewed WP7.1–7.8, ADRs 0012–0017, prior corrections,
expected outcomes and omissions. SV01–16 are VERIFIED at V5 within the
scope of the [control mapping](#coverage-and-open-boundaries). SV09–10
cover local Community isolation and SV14 covers functional limits.
The reviewer checked policy-derived expectations for five subjects across
13 operations, field projections, denied reads, activation races, commit
recovery, release blocking and audit saturation. No circular oracle,
new P0–P2 finding or reason to reopen a prior finding was identified.
All thirteen reviewed findings remain closed, including the migration
limitation below. No repeat V5 is required for this documentation change.

The reviewer reported 723 cases in 21 modules on Windows with the host
versions listed below, Python `-B`, plugin autoload disabled and
`pytest.main` with `-s -q -rs -p no:cacheprovider --tb=short`. Under a
process write guard 721 passed, zero skipped and zero deselected. Two
stopped at temporary Buildx directory creation.

* `tests/test_community_target.py::test_replacement_failure_cleans_both_volume_configurations`
* `tests/test_persistence.py::test_repeated_upgrade_requires_successful_probe`

Both passed separately with a simulated temporary directory. This verified
control flow and cleanup calls only. The reviewer did not repeat the full
regression, Docker or mutation runs. The earlier 1,090 supplementary passes,
12 mutation detections and all targeted selections are outside the total.

### Owner acceptance of residual limitations

The owner explicitly approved the following scope on 2026-12-23.

| # | Limitation | Accepted disposition |
| --- | --- | --- |
| 1 | H1/H2 HR functions | DEFERRED |
| 2 | A1 operational status API | DEFERRED |
| 3 | B02 timing variation | Open, accepted offline only |
| 4 | Neo4j Community | Local verification only. Licensed account separation, irreversible sealing and physical continuity require V6 |
| 5 | Synthetic identities and mandates | Offline fixtures only |
| 6 | Keycloak over HTTP | Isolated test network only |
| 7 | Shared audit capacity of 256 admissions | Bounded tests only. Retain saturation and loss accounting |
| 8 | Verification timestamps erased before migration 0004 | Historical reconstruction remains limited |
| 9 | Limited observation of external network calls | Accepted only under test isolation |
| 10 | No real external model transport | Deliberate scope boundary |
| 11 | Production load, network partitions and failover | DEPLOYMENT_REQUIRED |

### Owner-reported manual results

| Execution | Disposition | Passed |
| --- | --- | ---: |
| Full offline regression | VERIFIED | 3,024 |
| V4 isolated Neo4j constrained | VERIFIED | 95 |
| V4 isolated Neo4j unconstrained | VERIFIED | 14 |
| Enterprise integration with synthetic inputs | VERIFIED | Count unreported |

The three counted runs total **3,133 passes**. V4 covers applicable
database controls only. Enterprise integration and independent review are
separate pass decisions. The 973 targeted implementer passes are excluded
from the total. The owner supplied summaries without per-run SHAs, exact
commands, environments, skip counts, warnings or cleanup logs. Unreported
details remain unknown. The following fresh executions provide separate
run metadata for the same code. They do not reconstruct the owner's logs.

### Supplementary execution record

On 2026-12-23 all three commands in [Reproduction](#reproduction) ran at
`eb6e55fccc7709bff7eadb9b73417599f43ca6bc` in the clean working tree
before this edit. Git status remained clean and both baseline-to-candidate
and baseline-to-HEAD diff checks passed. The host used the Windows project
environment listed below. Both isolated runners reported Linux, Python
3.11.18, pytest 8.4.2 and pluggy 1.7.0. Compose specifies Neo4j
5.26.34 Community. Exact resolved image digests were not captured.

| Execution | Passed | Skipped | Deselected | pytest time | Exit | Cleanup |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Offline | 3,024 | 6 | 101 | 79.79 s | 0 | No Docker project |
| V4 constrained | 95 | 0 | 27 | 49.92 s | 0 | Confirmed |
| V4 unconstrained | 14 | 0 | 89 | 9.68 s | 0 | Confirmed |

No warnings appeared in the captured summaries. Two module-level skips
required isolated Neo4j opt-in for node and relationship ingestion. Both
modules ran in constrained mode. Four POSIX SIGTERM cases remain untested
on Windows. The mode filters select different test populations. These
repeats corroborate the 3,133 passes and are counted only once.

Sanitized console excerpts from the three supplementary runs follow.

```text
SKIPPED [1] tests\integration\test_node_ingestion_neo4j.py:38: requires explicit opt-in and isolated test-only Neo4j settings
SKIPPED [1] tests\integration\test_relationship_ingestion_neo4j.py:50: requires explicit opt-in and isolated test-only Neo4j settings
SKIPPED [4] tests\test_neo4j_integration_runner.py:319: POSIX SIGTERM cancellation
3024 passed, 6 skipped, 101 deselected in 79.79s (0:01:19)
Neo4j integration project: graphrag-neo4j-c2c97c78b26b5805d5ddfcd5673ca918
====================== 95 passed, 27 deselected in 49.92s ======================
Verified 95 passing live Neo4j tests.
Live Neo4j verification and cleanup succeeded (constrained).
Neo4j integration project: graphrag-neo4j-a9dea04d6f5d052f2d4b3f2b8f005ff9
====================== 14 passed, 89 deselected in 9.68s =======================
Verified 14 passing live Neo4j tests.
Live Neo4j verification and cleanup succeeded (unconstrained).
```

### Independent follow-up

The reviewer approved the correction on d9f0f61 with no new findings.
The storage classification finding in 133c844 was closed by 2c5c1a4.
The coverage regression in f90c726 was closed by d9f0f61. Separate
CONFLICT mutations at both initial and locked stream and build reads
escaped f90c726 and were all detected on d9f0f61. Both unmodified controls
passed. All eight incorrect journal ID mutations at transaction failures
and deterministic denials were detected.

The reviewer confirmed the original attempt IDs, separate events,
publication and revision checks, unchanged state, reconciliation retry,
both denial paths and the net saving of one reservation within 256 slots.
The review used actual controller, journal and test code with simulated
in-memory database access. The tree was clean before and after review
and the diff check passed. The reviewer did not independently repeat
Docker or the 973 targeted checks.

## Additional oracles

| Stress or fault | Requirement |
| --- | --- |
| Identity response at 65,536 bytes | Accept a valid object at the limit. Reject oversize, non-success and compressed bodies without consuming their remainder. A late response cannot extend login or session eligibility |
| Shared audit writer pool exhausted | Block the next admission without changing durable capacity, preserve the warning and resume after both connections return |
| SQL lock contention | Time out a competing admission, release locks, leave no partial admission and allow a fresh attempt |
| Lost activation acknowledgement | A real committed selector and its final outcome survive the client exception. A rollback leaves no success. Reconcile only the supplied attempt |
| Active question time expires at finalization | Withhold the prepared answer, clear focus and record a correlated resource denial. The publication-switch case must still report publication invalidation |
| Delivery retry and saturation | Preserve every completed ID through restart and delivery. Alarms must distinguish exhaustion, admission loss, failed sends and expired claims |

## Coverage and open boundaries

Read this delta with the [Phase 6 control inventory](security-verification.md),
its [acceptance record](security-phase-6-acceptance.md) and the
[Phase 7 decision log](phase-7.md). Phase 6 acceptance applies only to
that baseline. Keep H1, H2 and A1 deferred and B02 timing variation open.
The offline decision leaves every deployment row
[DEPLOYMENT_REQUIRED](enterprise-deployment-readiness.md).

| Controls | Implementer checks and failure oracle | Remaining deployment evidence |
| --- | --- | --- |
| SV01–02 | Real local login and active session checks. Signed fixtures cover wrong issuer, nonce, session, expiry, callback replay and outages. The owner export must match the assignment and purpose | DR01–04. Approved business decisions, provenance, authentication operations and clock policy |
| SV03–06 | Separate mandates and scoped retrieval. Verify approved and hidden skills on the same employee, evidence references, policy tests and paired projections. No wider live-operation coverage is inferred | DR01, DR03, DR06, DR11. Source integrity, population scale and timing |
| SV07–08 | Browser owner isolation, final rechecks, blocked release, focus clearing and disclosure without approval. The deterministic provider and internal networks remain mandatory | DR02, DR08. Actual session routing, approved transport and outbound inspection |
| SV09–10 | Role and migration probes, two Community generations, drain, replay, seal, switch, replacement under the same name and withdrawal | DR05–06. Licensed role permits and denials, irreversible fencing, clones, routing and failover |
| SV11 | PostgreSQL attempt ownership, failed finalization, competing activations and commit ambiguity. Verify the journal from a separate account after reconnect | DR07, DR12. Operational recovery, exclusive ownership under failover, backup restore and incident drills |
| SV12–13 | Durable admission, duplicate rejection, restart, delivery retries, local alarms, C3 diagnostics and isolated builder selection | DR09–10. Independent tamper evidence, actor attribution, retention, deletion, secret lifecycle and alert routing |
| SV14–15 | Identity body and elapsed limits, pool pressure, lock contention, callback and work budgets, busy conversation and last-slot races | DR11–12. Approved workloads, service objectives, sustained capacity and recovery targets |
| SV16 | CLI refusal, no local fallback, explicit disposable runner and controlled cleanup. The browser test is separate from application dispatch | DR13. Independent review, responsible owners and explicit release authority |

## Regression anchors

* d37ec30 changed build finalization. Check both admissions after a failed
  update, SQL rollback, quarantine and lost reservation acknowledgement.
  Verify attempt history after continuity denial and the migration from 0003.
  Previously erased timestamps cannot be reconstructed. Expiry is denied.
* 5238067 isolated Buildx. The offline runner tests simulate a selected
  remote builder and check both builds and cleanup on failure. Actual image
  builds use the verified local context only.
* 156615d required the caller's activation UUID before the attempt. A race
  for one candidate must have exactly one confirmed attempt. Rebuild and
  reconciliation lookup outages must be distinct from eligibility denials.
  In the new SQL drill the client loses the result of a real commit or
  rollback at the dialect boundary. A fresh pool must observe the matching
  selection, journal completion and revision. Withdrawal or a competing
  successful retry makes the older attempt conflict.
* faf8d52 fixed release classification. The joined test now checks the
  resource deadline and publication invalidation separately on A, followed
  by fresh evidence on B. Neither denial may overwrite a completed question.
* 3c889c0 corrected the 64 KiB OIDC response check. Four offline counting
  stream tests failed before correction. A buffered request consumed the
  tail or started decoding an unwanted body. Request identity encoding,
  inspect status and declared size, and bound the accumulated raw bytes
  before parsing. Reject compressed responses in this local client. The
  three-second per-request elapsed check runs at response boundaries and
  between chunks, alongside HTTPX timeouts. It rejects late results but
  cannot preempt a blocked system call. It does not bound browser memory,
  transport buffers or total process memory.

## Reproduction

Use the pinned implementation below in a clean tree. Install the optional
dev, persistence and identity dependencies. Record the full SHA, platform,
dependencies, commands, results, skips and reviewer disposition. Keep C3
details and secrets out of the report. Run the integration scenario
separately as shown in the implementer record.

```powershell
git status --short --branch
git rev-parse HEAD
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live"
.\.venv\Scripts\python.exe -B scripts/run_neo4j_integration.py --mode constrained
.\.venv\Scripts\python.exe -B scripts/run_neo4j_integration.py --mode unconstrained
```

For V5, review the baseline and complete delta independently, including
the expected decisions, role boundaries, earlier findings, unchecked
assumptions and actual results. Record acceptance or hold with the reasons.
Repeat relevant verification on a new candidate after code, test or tool
changes. A documentation-only record may reference the pinned revision.
No release decision follows from a passing local run.

## Candidate and implementer evidence

Implementation candidate `d9f0f613b9667fd066e9f844df376304eb721220`.
The targeted suite and joined integration started on the clean candidate.
An earlier follow-up accepted the production fix in 2c5c1a4 and
marked test coverage in f90c726 PARTIAL. The correction changes tests only.
The owner's follow-up accepted 96c48c8 and marked 133c844 PARTIAL.
The previous candidate `133c844ec1226b1857160708fa457a71892fb975` passed
973 targeted cases and the joined scenario but missed change transaction
startup. The earlier 6493a22 passed 969 targeted cases and the joined scenario.
The clean supplementary run revision and its delta are recorded above.

### Review corrections

* P2 test coverage, SV11–13, commit d9f0f61. In f90c726 the single
  reconciliation after the lookup loop used the final reconciliation
  input. All four failed activation IDs had been overwritten. A temporary
  test wrapper tracked IDs supplied to activate and returned CONFLICT for
  those IDs after calling the real reconciliation method. The PostgreSQL
  suite passed with this fault before correction. With the same fault,
  the corrected test reported all four mismatches for initial and locked
  stream and build reads. The wrapper was removed before the passing runs.
  Each activation now matches its own journal event ID, publication and
  expected revision. A fresh controller reconciles the original ID inside
  the iteration. Verify UNCHANGED, a distinct completed reconciliation
  event at revision zero and unchanged selection and candidate. Retain the
  separate retry after reconciliation lookup failure. Transaction boundary
  and validation denial tests also check activation event IDs.
  The four restored calls consume four admissions. Sharing two builds and
  one initial activation across the missing and expired candidate cases
  saves five. Both denials retain independent attempts and outcomes. This
  leaves one more slot before saturation than f90c726. Keep the 256-slot
  limit, saturation race, loss counts and delivery checks unchanged.
* P2 follow-up, SV11–13, commit 2c5c1a4. Validation in 133c844 only began
  after opening the change transaction. The new helper enters the transaction
  under validation and exits it outside validation. The separate locked
  read checks stay in place. The PostgreSQL test
  helper `check_change_boundary` covers activation, withdrawal,
  quarantine and invalidation on failed continuity. Before correction all
  four cases failed. Injected checkout timeout and SQLAlchemy begin failure
  produced UNKNOWN/PUBLICATION without a publication update. After correction
  all eight faults produce FAILED/DATABASE. In all four flows an exception
  after the first actual UPDATE still produces UNKNOWN/PUBLICATION. The
  test checks rollback, connection return and the completed event through
  the audit reader. Faults are transient so the journal can finalize.
  Persistent journal loss may leave an incomplete admission. The separate
  lost commit acknowledgement test remains required.
  At 2c5c1a4 the PostgreSQL-only run passed but the joined run failed to
  open the later audit conversation. The new cases used 21 additional
  admissions in the shared 256-slot journal. Reusing verified candidates
  after checking unchanged state saves 22 admissions across setup and
  repeated reconciliation in f90c726. Each injected fault retains a separate event.
  No journal records are cleared and no capacity limit is increased.
* P2, SV11–13, commit 133c844. Four PostgreSQL cases reproduced completed
  UNKNOWN/PUBLICATION entries for SQL errors reading the stream or build
  during activation and quarantine. The previous activation test expected
  UNKNOWN. Validation exited before transaction error translation. Enclose
  each read transaction in validation and translate locked lookup errors
  locally before any writes. The restricted reader now checks FAILED/DATABASE,
  unchanged selection and recoverability. Deterministic refusals remain
  DENIED/PUBLICATION. The commit ambiguity drill remains separate. These
  changes classify new events only. Preserve historical journal entries.
* P2, SV01–03, commit 96c48c8. Three offline cases reproduced acceptance
  of an empty role set in the account check, matching mandate snapshot and
  signed login. The general principal validates each role without requiring
  one. Enforce the stricter owner contract in SyntheticAuthority.account.
  Login must deny even with signed IdP roles. Revocation invalidates the
  session and restoring the assignment cannot reopen it. The original
  successful login stays recorded. Purpose and resource checks still apply.

The PostgreSQL-only command
`python -B scripts/run_persistence_integration.py` passed after correction.
The combined regression commands for the candidate follow.

Windows, Python 3.11.9, pytest 8.4.2, HTTPX 0.28.1, PyJWT 2.15.1,
SQLAlchemy 2.0.59, psycopg 3.3.10 and Neo4j driver 6.4.1 on the host.
The Docker checks used the repository's isolated integration environment.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider --tb=short tests/test_identity.py tests/test_local_login.py tests/test_identity_response_limits.py tests/test_synthetic_authority.py tests/test_authorization.py tests/test_governance_boundaries.py tests/test_security_projections.py tests/test_security_isolation.py tests/test_security_failures.py tests/test_enterprise_conversation.py tests/test_enterprise_integration.py tests/test_conversation_audit.py tests/test_audit.py tests/test_durable_audit.py tests/test_publication_audit.py tests/test_publication.py tests/test_governed_ingestion.py tests/test_published_retrieval.py tests/test_persistence.py tests/test_persistence_runner.py tests/test_community_target.py tests/test_login_integration_config.py tests/test_neo4j_integration_runner.py tests/test_resource_budgets.py tests/test_resource_benchmarks.py tests/test_database.py tests/test_cli.py tests/test_config.py
.\.venv\Scripts\python.exe -B scripts/run_persistence_integration.py --enterprise
```

* V1 self-review identified the buffered OIDC response path described above.
  The shared reader covers token exchange, signing keys and introspection.
* V2 targeted regression passed 973 cases. Four POSIX signal cases in
  test_neo4j_integration_runner.py were skipped on Windows. The candidate
  run reported `973 passed, 4 skipped in 20.41s` and exited with code 0.
* V3 integration passed, including migrations, browser login, graph switch,
  both blocked releases, selector recovery, admission pressure, restart,
  delivery and cleanup. The candidate run for project
  `graphrag-pg-1f40d9c25ced13b20c3b0fe3df20f226` reported
  `Persistence integration passed.` and exited with code 0.
  The commit exception and clock advance were injected.
  Network partitions, production load and failover remain unverified.

See the [current assessment](#adr-0011-assessment) for the owner's
manual results and the scope of independent approval.
