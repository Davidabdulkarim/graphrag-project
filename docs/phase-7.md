# Phase 7 – Enterprise infrastructure and integration

[ADR 0012](adr/0012-enterprise-infrastructure.md) governs this work.
**Phase 7 closed on 2026-12-23 for synthetic offline use.** The
[final decision](phase-7-verification.md#adr-0011-assessment) supersedes
the interim dispositions in this work log.
Acceptance covers a synthetic local browser client and real local infrastructure.
[Deployment approval](enterprise-deployment-readiness.md) remains blocked.
Record separate permit and denial oracles before implementing each adapter.

## WP7.1 baseline

On 2026-12-21 the clean starting revision was
`5fee3e8455cd254ae7ab92f70c67d4b588abf0ff`. Relative to the
[Phase 6 record](security-phase-6-acceptance.md), cc5ed77 changes ingestion
quarantine and conversation limits. Preserve quarantine on uncertain effects,
byte checks before clarification classification and shared resolution/retrieval
charges on follow-up. B02 timing variation remains unresolved for V6.

Targeted checks on that baseline with the project Python 3.11 environment
(`python -B -m pytest -q -p no:cacheprovider` with the following test files):

* 160 passed in tests/test_governed_ingestion.py, tests/test_enterprise_conversation.py and tests/test_audit.py.
* 37 passed in tests/test_resource_budgets.py, tests/test_publication_audit.py and tests/test_conversation_audit.py.

These are targeted regression results. Retain ADR 0011 full regression,
both isolated Neo4j modes, clean candidate and independent V5 review for closure.

## Acceptance matrix

| WP | Controls | Deployment links | Required evidence |
| --- | --- | --- | --- |
| 7.1 | SV01–16 | DR01–13 | Baseline delta, boundaries, deferred operations and release block |
| 7.2 | SV09,13,16 | DR05,10 | Empty upgrade, repeated migration, restart, distinct accounts, denied DDL and incompatible schema refusal |
| 7.3 | SV10–12 | DR06,07,09,12 | ADR 0012 audit prerequisite, competing activations, crash reconciliation, monotonic withdrawal |
| 7.4 | SV09–11 | DR05–07 | Isolated targets, denied reader writes, full verifier visibility, stale handle and drain failures |
| 7.5 | SV12–13 | DR09,10,12 | Restart, inaccessible journal, saturation, interrupted delivery, deduplication and recovery |
| 7.6 | SV01–07,16 | DR01–04 | Browser login, invalid assertions, revoked account, expired mandates and cross-owner denial |
| 7.7 | SV01–16 | DR01–12 | Synthetic answer, denial during graph change, dependency outages and zero external model traffic |
| 7.8 | SV01–16 | DR01–13 | Resource limits, failure drills, independent review and outstanding V6 evidence |

Keep H1/H2/A1 deferred. Use focused tests per change. Capture exact revisions,
commands and gaps for acceptance. Do not equate missing licensed tests with passes.

## Edition limits

Community Docker is the repeatable default. It cannot prove the required
database privilege matrix. [Desktop](https://neo4j.com/legal-terms/desktop-license/)
is for individual internal development. Require explicit applicable terms for
standalone Enterprise Docker and shared CI. Prepare tests before starting a
[limited evaluation](https://neo4j.com/legal-terms/software-eval-agreement/).
Enterprise and AuraDB Business Critical require separate DR05–06 evidence.
No automatic license acceptance or paid services.

## WP7.2 local infrastructure check

Use Python 3.11+, a local Linux Docker engine (API 1.44+), and Compose v2.
From the repository root in PowerShell:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,persistence]"
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_persistence.py
.\.venv\Scripts\python.exe -B scripts/run_persistence_integration.py
# Include the WP7.6 browser scenario and separate Keycloak database
.\.venv\Scripts\python.exe -B scripts/run_persistence_integration.py --identity
```

The script uses a separate Compose file, a random project and disposable
credentials. Both image builds explicitly select the verified local context
as builder in a new temporary Buildx directory. The runner ignores inherited
Buildx and BuildKit settings and disables Compose Bake. Use a Compose version
supporting `build --builder`. Keep Docker access trusted. Container environments can be
inspected by Docker operators. No host ports are published. Pulling images
and building the migration image require network access. The running services
use internal networks. The original WP7.2 Keycloak check proved startup
only. WP7.6 adds a disposable realm and browser login checks.

On an empty cluster the bootstrap provisions accounts and the control schema.
The migration job alone gets the migrator login among application services.
An isolated probe checks all five runtime accounts for wrong grants. Never
give a real application this probe's combined credentials. Service pools
verify login, database and a single matching revision at startup. The first
revision creates empty namespaces. New tables require explicit reviewed grants.
For each later revision add an upgrade test from the previous head.

Before migration each account must connect and confirm its identity and
database. Only a missing schema or table or a permission denial while reading
`control.alembic_version` counts as the expected refusal. An unavailable
database or a readable but incompatible revision fails this check.

The runner checks the revision and runtime grants after the first upgrade,
after restart with the same volume and again after the repeated upgrade.
The revision table must be read-only for every runtime account, including
column grants. The runner verifies project cleanup. Its final teardown destroys
only the generated project's test data. After forced interruption inspect the
printed project name and Docker project labels before any manual cleanup.
The ordinary development database and Neo4j harness are independent.

No persistent controller or journal is wired here. The runtime entry points
and the Phase 6 recorder remain unchanged. Future deployment requires its own
secret delivery, verified TLS, backup and restore checks and approval.

WP7.2 local infrastructure accepted on 2026-12-21. The commands above
with --identity and pytest including test_audit.py and test_publication_audit.py
passed (53 targeted cases and one disposable integration). This closes the
first revision only.

## WP7.3 local publication control

[ADR 0013](adr/0013-durable-publication.md) describes the trusted publisher,
reader, recovery steps and evidence limits. The same persistence runner now
upgrades from 0001_boundaries through 0002_publication_audit to
0003_publications, seeds a verified attempt and upgrades to
0004_attempt_evidence. The probe includes controller tests with synthetic graph
targets, a second real PostgreSQL restart and a fresh client at saturation.
Only the disposable test probe holds multiple runtime credentials.

On 2026-12-21 the final local run of
`python -B scripts/run_persistence_integration.py --identity` passed,
including 12 container test cases, service readiness and project cleanup.
An earlier migration attempt failed with SQLSTATE 42601. Corrected the
function delimiter and reran the empty-cluster upgrade. Self-review also
extended transactional completion to failed builds and added an interruption
between the two audit completions. No independent release review is implied.

Targeted regression (337 passed):

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider tests/test_persistence.py tests/test_governed_ingestion.py tests/test_publication.py tests/test_published_retrieval.py tests/test_audit.py tests/test_publication_audit.py tests/test_conversation_audit.py tests/test_enterprise_conversation.py tests/test_resource_budgets.py
```

The local controller uses the existing synthetic Target contract. Real graph
isolation and database privilege verification remain WP7.4. The bounded
publication journal does not replace the offline conversation recorder.
General persistent delivery, retention and tamper controls remain WP7.5.

### WP7.3 review follow-up (SV09–11, DR05–07)

Starting from clean `f19ebc6c493b6ada4e1e27a563acb129fe9418f5` on Windows,
the new checks in `python -B scripts/run_persistence_integration.py` reproduced
seven failures against the original controller (10 passed, one deselected
for the later restart). The failed run stopped before saturation.

| Finding | Reproducer and correction |
| --- | --- |
| P1, independent journal completion | Fail either final update after a schema or reconciliation failure. Both tickets previously closed on context exit. Disable standalone completion before committing ownership. Check both admissions, attempt, evidence and quarantine, including lost reservation acknowledgement. |
| P2, historical evidence | Replay a failed build, change generation and deny activation. The mutable build timestamp disappeared. Persist the full snapshot by attempt and compare history across denial. Check upgrade and denied publisher changes to snapshots. |
| P2, refusal classification | Expire a verified replacement or request a missing ID. Both used the default unknown outcome. Record validation denials within the database error boundary and verify unchanged selection. Inject a storage error separately and require unknown. |

Local results on 2026-12-21 (Python 3.11.9, working tree based on the SHA
above). The WP7.3 command with `tests/test_community_target.py` appended
passed 347 tests. The corrected PostgreSQL runner passed. After tightening
rollback assertions and keeping the clock check immediately before publishing,
`python -B scripts/run_persistence_integration.py --governance` passed including
Community isolation, restart, saturation and cleanup.
`python -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live" --tb=short`
passed 2944 tests, skipped six (two isolated Neo4j opt-ins and four POSIX
signal cases) and deselected 101. See ADR 0013 for the recovery limit on
timestamps lost before migration. Acceptance remains PARTIAL pending a
pinned candidate, both V4 modes, independent V5 review and V6 evidence.

## WP7.4 local isolation evidence

On 2026-12-21 the implementation recorded at
`3e394634c4a175b88587de0df999539d8830027f` passed the WP7.3 targeted
command with `tests/test_community_target.py` appended (347 passed).
`python -B scripts/run_persistence_integration.py --governance` passed
the [Community scenario and cleanup](neo4j-isolation-acceptance.md) and
the PostgreSQL checks on the local Linux Docker engine. No Enterprise or
AuraDB instance was used. See [ADR 0014](adr/0014-neo4j-isolation.md).

| Scope | Local evidence | Outstanding |
| --- | --- | --- |
| WP7.4A | Separate stores, failed schema check, exact replay, verification, changed authorized projection and active pin invalidation | Production isolation |
| WP7.4B | Privilege matrix specified. Community rejected the write probe in database read-only mode | Licensed permits and denials for distinct service accounts, including DDL and complete verifier visibility |
| WP7.4C | Live pending transaction blocked sealing. Store IDs survived mode changes. Replacing B under its old name blocked old and new readers at revision 2. Withdrawal advanced to 3 | Irreversible fencing, cloned stores, aliases, routed retries, failover and privileged operators |
| WP7.4D | Individual Desktop development and standalone licensed testing kept separate | Confirm applicable rights before any licensed run |

During development, the first seal probe required the wrong refusal code.
The pinned server returned WriteOnReadOnlyAccessDatabase. A new empty
replacement started directly read-only left neo4j offline, so the final
test initializes only the fresh replacement writable before checking it
read-only. Cleanup detected a detached B volume on that failed run. It was
removed after checking project ownership. The runner now tears down both
volume configurations and checks for leftovers. Neither a connection failure
nor a writable replacement counts as successful replacement verification.

DR05–07 remain deployment requirements. At WP7.4 conversation and read events
used the bounded offline recorder. Publication events used the durable journal.
This is targeted local evidence, with V5 and V6 outstanding.

## WP7.5 local audit evidence

On 2026-12-22, starting from d37ec30, the local PostgreSQL integration
added durable activity recording and transactional delivery for both
journals. The offline recorder remains available for synthetic work.
See [ADR 0015](adr/0015-durable-audit.md) and the
[operations procedure](audit-and-configuration.md#durable-integration).

* The WP7.3 targeted command plus test_community_target.py,
  test_durable_audit.py, test_security_failures.py and test_security_isolation.py
  passed 369 tests, including alarm thresholds and failed finalization.
* `python -B scripts/run_persistence_integration.py --governance` passed
  upgrade through 0005, restricted grants, activity correlation, successful
  reads tied to both publication IDs across Community graph replacement,
  rollback, saturation, abandoned claims across PostgreSQL restart, invalid
  and lost receipts, concurrent delivery and cleanup. The synthetic file
  receiver's final IDs matched the completed events across both journals.
* `python -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live" --tb=short`
  passed 2953 tests, skipped six (two Neo4j opt-ins and four POSIX signal
  cases) and deselected 101.

Acceptance remains PARTIAL. Both V4 modes, independent V5 and V6 deployment
evidence remain outstanding. Local counters and alarm rules require external
monitoring. No production sink, tamper protection, automated deletion or
backup restore exercise is claimed.

## WP7.6 local identity evidence

On 2026-12-22, starting at f526be2, the synthetic test client added
browser login and current account and authority checks. See
[ADR 0016](adr/0016-local-browser-identity.md) and the
[test commands and acceptance oracles](identity-acceptance.md).

* The targeted suite passed 329 tests. Signed offline cases exercise
  invalid assertions, callback replay, failed audit completion, session
  mismatch, clock jumps and dependency failures. Authority tests cover
  revocation, conflicts, late results, mandate expiry and UTC rollover.
* `python -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live" --tb=short`
  passed 3006 tests, skipped six (two isolated Neo4j opt-ins and four POSIX
  signal cases) and deselected 101.
* `python -B scripts/run_persistence_integration.py --identity` passed
  Chromium login for two synthetic owners, Keycloak account disablement,
  denial on the existing session and continued eligibility of the unrelated
  account. The separate PostgreSQL probe verified successful owner resets,
  identity denials for question, reset and close, and zero graph or provider
  events for this scenario. Journal restart, delivery and cleanup passed.
* At implementation revision `3623e57`,
  `python -B scripts/run_persistence_integration.py --identity --governance`
  passed with both Neo4j Community stores, Keycloak, Chromium and the two
  PostgreSQL services in one disposable project. The scenarios ran in
  sequence against a shared journal with separate configuration references.
  Graph reads still used the WP7.4 synthetic principal.

The initial browser test timed out following a redirect without a listener.
The driver now consumes the authorization response at the login form
submission. The first introspection then refused the token. Adding the
login client to the access token audience allowed verification with the
server's checks intact. No production redirect endpoint was exercised.

Authority exports remain trusted synthetic inputs. Business decisions,
real owner provenance, clock policy and identity operations need DR01–04
evidence. The combined answer path belongs to WP7.7. Acceptance remains
PARTIAL pending ADR 0011 verification and deployment review.

## Post-WP7.6 review

Starting from b018c2d on 2026-12-22, both offline builder tests failed
before the fix with inherited remote builder configuration. They use a
simulated Docker CLI. No repository context was sent to a remote builder.
Both local runners now share environment filtering and an isolated Buildx
store. The persistence runner explicitly selects the verified builder for
the migration and browser images. A trusted local daemon and CLI remain
prerequisites. Local builds still download dependencies.

The PostgreSQL regression first demonstrated that the durable API could
not accept a caller's ID. With the old API, concurrent activations of one
candidate at revision zero both reconciled as CONFIRMED after simulated
lost responses. The same run reproduced DENIED/PUBLICATION on an injected
SQL failure during a rebuild lookup. See [ADR 0013](adr/0013-durable-publication.md)
for the required durable API change and outcome distinctions. No schema
change or additional inspection grant was needed.

The WP7.3 targeted command plus test_persistence_runner.py,
test_neo4j_integration_runner.py, test_durable_audit.py and
test_community_target.py passed 411 cases with four POSIX skips.
`python -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live" --tb=short`
passed 3008 tests, skipped six and deselected 101. The first combined run
found an indentation error in the updated graph test outside offline
collection. All scripts compiled after correcting that call.

The corrected code recorded in 156615d passed
`python -B scripts/run_persistence_integration.py --identity --governance`.
Both local builds, graph replacement, browser login, restart and delivery
checks passed with project cleanup. In the same-candidate race only the
winning attempt returned CONFIRMED. The other returned CONFLICT. The
database rejected reuse of the winning ID. Storage faults during rebuild
lookup, verification and reconciliation now produce FAILED/DATABASE for
the affected operation. The activation outage case retained UNKNOWN
at this revision. The WP7.8 review correction below supersedes that expectation.
This local evidence leaves formal verification and deployment gates open.

## WP7.7 integrated synthetic client

Starting from f18554e on 2026-12-22, the new `--enterprise` scenario
connects the authenticated browser session to the actual published graph
through EnterpriseConversation. See [ADR 0017](adr/0017-integrated-synthetic-conversation.md)
and the [oracles and reproduction commands](enterprise-integration-acceptance.md).

The existing final check prevented withdrawal from releasing evidence,
but a new assertion reproduced an AUTHORITY reason for an invalidated
publication. The release checks now share the publication binding's
failure classification. The completed question and its separate denial
retain their original correlation. The old expiry test now distinguishes
publication expiry from principal and mandate expiry.

The targeted suite passed 265 tests. The full
`python -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live" --tb=short`
run passed 3013 tests, skipped six (two isolated Neo4j opt-ins and four
POSIX signal cases) and deselected 101.

The implementation recorded in 12dd91f passed
`python -B scripts/run_persistence_integration.py --enterprise`.
The authenticated conversation returned the permitted subset on A and
the changed subset on B. The intervening prepared answer was blocked
with reason PUBLICATION. A separate inspection probe confirmed the
correlated journal events and denials for selector failure, authority
timeout and unapproved disclosure. The writer outage prevented admission.
The socket guard observed Keycloak and Bolt traffic and no unexpected
Python connections. No provider SDK was loaded. The original account,
graph replacement, PostgreSQL restart, delivery and cleanup checks passed.

Keep acceptance PARTIAL. WP7.8, both V4 modes, independent V5 and
deployment evidence including V6 remain open. No enterprise transport
or production account was enabled.

## WP7.8 verification and acceptance

The [verification record](phase-7-verification.md) pins the implementation,
maps SV01–16 to DR01–13 and records the targeted V1–V3 evidence. It covers
the OIDC response limit correction, previous review findings and additional
transaction, audit and answer release failure drills.

The [ADR 0011 assessment](phase-7-verification.md#adr-0011-assessment)
supersedes the interim status reports above. The owners reported 3,024
offline passes, 95 constrained and 14 unconstrained Neo4j passes,
plus successful enterprise integration. Both P2 findings are closed.
The independent V5 reviewer approved WP7.1–7.8 and SV01–16 within the
synthetic scope on `d9f0f613b9667fd066e9f844df376304eb721220`. The owner
explicitly accepted [all eleven limitations](phase-7-verification.md#owner-acceptance-of-residual-limitations).
[Logged supplementary runs](phase-7-verification.md#supplementary-execution-record)
on documentation-only successor eb6e55f reproduced the three counts and
confirmed both isolated cleanups. Original per-run owner metadata remains
incomplete. WP7.8 and Phase 7 are closed for offline use. V6 remains
DEPLOYMENT_REQUIRED and production activation is blocked.

### WP7.8 review corrections

Two P2 findings were reproduced and corrected after the first handoff.
Read failures during activation and quarantine now record FAILED/DATABASE.
This supersedes the earlier requirement to expect UNKNOWN on an initial
activation lookup. Preserve uncertainty across the mutation boundary.
Synthetic account eligibility now requires a nonempty owner role assignment.
Use the revised [candidate and evidence](phase-7-verification.md#candidate-and-implementer-evidence)
for the final acceptance checks.

The independent follow-up accepted the role correction and identified a
remaining gap before locked reads. Commit 2c5c1a4 includes connection
acquisition and transaction startup in the pre-write checks for activation,
withdrawal, quarantine and candidate invalidation. The mutation and commit
rules remain unchanged.

The next independent review accepted 2c5c1a4 and found a coverage gap in
f90c726. Commit d9f0f61 restores reconciliation of the four original failed
activation IDs and checks their journal correlation. Shared denial setup
keeps the scenarios within the existing journal budget. See the
[mutation and regression evidence](phase-7-verification.md#review-corrections).
The independent reviewer accepted the revised tests. All four individual
recovery mutations and eight journal ID mutations were detected. No new
findings were reported.
