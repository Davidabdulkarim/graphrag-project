# Phase 7 verification and handoff

Starting revision aa59d3e. [ADR 0011](adr/0011-independent-security-verification.md)
governs acceptance. Only implementer checks V1–V3 are in scope for WP7.8
here. Leave the manual offline regression, both V4 modes, independent V5
review and V6 deployment decisions to the owners. Keep activation blocked.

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
Status for Phase 7 as a whole is PARTIAL. Every deployment row remains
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

## Owner handoff

Use the pinned implementation below in a clean tree. Install the optional
dev, persistence and identity dependencies. Record the full SHA, platform,
dependencies, commands, results, skips and reviewer disposition. Keep C3
details and secrets out of the report. The following owner checks remain
pending. They are separate from the automated integration scenario.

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
The owner's latest follow-up accepted the production fix in 2c5c1a4 and
marked test coverage in f90c726 PARTIAL. The correction changes tests only.
The owner's follow-up accepted 96c48c8 and marked 133c844 PARTIAL.
The previous candidate `133c844ec1226b1857160708fa457a71892fb975` passed
973 targeted cases and the joined scenario but missed change transaction
startup. The earlier 6493a22 passed 969 targeted cases and the joined scenario.
Verify clean status again at the pinned revision for acceptance.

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
  test_neo4j_integration_runner.py were skipped on Windows.
* V3 integration passed, including migrations, browser login, graph switch,
  both blocked releases, selector recovery, admission pressure, restart,
  delivery and cleanup. The commit exception and clock advance were injected.
  Network partitions, production load and failover remain unverified.

Disposition remains PARTIAL pending the owner checks above. The new
candidate awaits independent review and manual final verification.
