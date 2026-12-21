# Phase 7 – Enterprise infrastructure and integration

[ADR 0012](adr/0012-enterprise-infrastructure.md) governs this work.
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
