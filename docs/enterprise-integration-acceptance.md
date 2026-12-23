# WP7.7 synthetic enterprise integration

Starting revision f18554e. Record these oracles before wiring the client.

| Boundary | Permit | Denial or failure |
| --- | --- | --- |
| Identity and owner | Chromium signs into the disposable realm. Recheck the live session on the conversation path | A disabled account cannot reuse the conversation. Preserve the WP7.6 cross-owner checks |
| Authority | Effective synthetic employee assignment and a separately supplied skill catalogue | An unavailable owner export cannot reuse prior grants or return evidence |
| Publication | Selected sealed A yields the approved skills of EMP-000001 with evidence references | Selector failure blocks the question. Switching to B after preparing an answer on A blocks its release |
| Recovery | A fresh question in the same conversation sees B's changed skills | Never continue with a stale pin or rely on focus to recover an answer |
| Audit | One conversation, distinct requests, correlated reads and offline steps, explicit blocked release and durable delivery | No question admission on writer outage. No sensitive payload in diagnostics |
| Transport | Only the offline exchange is available. Internal networks, fixed destinations, no provider credentials | Reject external network attempts and fail the run even if a dependency suppresses an error |

Keep the enterprise CLI closed. Test data and accounts are synthetic.
Target limits apply unchanged. This check is separate from deployment approval.

## Reproduce

Use the [local Docker prerequisites](phase-7.md#wp72-local-infrastructure-check)
and a trusted Linux container engine with memory for two Community JVMs,
Keycloak, two PostgreSQL services and Chromium. Run from the repository root.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,persistence,identity]"
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider --tb=short tests/test_enterprise_integration.py tests/test_community_target.py tests/test_persistence_runner.py tests/test_published_retrieval.py tests/test_enterprise_conversation.py tests/test_conversation_audit.py tests/test_resource_budgets.py tests/test_security_isolation.py tests/test_security_failures.py tests/test_login_integration_config.py tests/test_local_login.py tests/test_synthetic_authority.py tests/test_durable_audit.py
.\.venv\Scripts\python.exe -B scripts/run_persistence_integration.py --enterprise
```

The new flag includes the existing graph and browser checks. Supplying
`--identity --governance` alone continues to run the separate WP7.6
scenarios. No host ports, model API keys, real credentials or paid services
are needed. The runner selects the local builder and tears down its random
project. Image builds and pulls require network access. Runtime networks
are internal. See [ADR 0017](adr/0017-integrated-synthetic-conversation.md).

## Expected evidence

The application checks the answer in memory. The inspection probe reads
only the matching synthetic configuration and conversation events. The
sequence below covers eight attempts in one authenticated conversation.

| Attempt | Expected effect |
| --- | --- |
| Skills on A | Evidence references, Process improvement and Talent acquisition. Exclude Coaching and Stakeholder management |
| Audit writer SQL fault | No admission or budget charge. Return a generic failure |
| Selector SQL fault | Binding denial before a successful read or charge |
| Simulated external destination | No approval. Deny disclosure before a successful offline step or charge |
| Authority timeout | Deny retrieval without reusing the prior successful decision |
| Active deadline after preparation | Advance only the elapsed question clock by 60 seconds. Keep both charged steps and deny release for resource exhaustion. Clear focus |
| Switch after preparing another answer on A | Preserve the prepared question and record a correlated release denial for publication change. Discard focus |
| Fresh skills on B | Only the two approved changed skills, with fresh evidence and no original names |

The SQL and authority faults are injected in the client process. They do
not require stopping shared services. The graph switch uses a real selector
transaction in the independent publisher. Require seven distinct admitted
request IDs, two successful publication revisions, four prepared
questions and two distinct blocked releases. The later WP7.6 browser scenario also
checks account disablement and cross-owner denial. Restart and outbox
checks compare all completed IDs with the receiver.

The client rejects unexpected Python network destinations and verifies
that it observed connections to Keycloak and Neo4j. It checks for loaded
provider SDKs. This is scoped local evidence, without packet capture.
Review only sanitized failures and approved C3 records. Never dump a
browser response, tool payload or token to diagnose a refusal.
