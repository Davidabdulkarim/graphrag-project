# Phase 6 security verification matrix

Use [ADR 0011](adr/0011-independent-security-verification.md) for status and
review rules. Baseline `59994f7fdf934f78f5556ebb88270935aa2a320b`.
V1 identifies the controlling code. The V2/V3 column identifies executable
evidence for the stated scope. V4 applies to SV09–11 and database-backed
selection in SV03–06. V4 is VERIFIED for the owner-approved isolated runs
in both modes, including cleanup. See the acceptance record for count differences.
Other controls are NOT_APPLICABLE at V4 because the harness has no authentic
enterprise identity, provider, operator or deployment. V5 covers every row.
V6 is DEPLOYMENT_REQUIRED throughout. Review and final status are recorded
in the [Phase 6 acceptance record](security-phase-6-acceptance.md).

## Control inventory

| ID | ADR and V1 control | V2/V3 expected result and permanent tests | Residual boundary |
| --- | --- | --- | --- |
| SV01 | 0005 [identity](../src/graphrag/identity.py) | Reject unknown issuers for owner reuse and stale snapshots. [Principal](../tests/test_identity.py), [owner](../tests/test_enterprise_conversation.py) | Actual caller authentication |
| SV02 | 0005–06 [purpose](../src/graphrag/authorization/policy.py) | Match request, subject, purpose and effective time. [Lifecycle](../tests/test_authorization.py), [UTC](../tests/test_governance_boundaries.py) | Authoritative calendar and freshness |
| SV03 | 0004–06 [grants](../src/graphrag/authorization/policy.py) | Combine only complete mandates. [Reporting](../tests/test_reporting_scope.py), [project ownership](../tests/test_authorization.py) | Upstream reconciliation |
| SV04 | 0004/06 [projection](../src/graphrag/authorization/retrieval.py) | Omit unapproved fields and retain classification floors. [Field ceilings](../tests/test_authorization.py) | Authoritative text classification |
| SV05 | 0006 [evidence](../src/graphrag/qa_evidence.py) | Require approved links, endpoints and valid evidence. [Projection](../tests/test_qa_evidence.py), [semantic checks](../tests/test_retrieval_validation.py) | Source integrity |
| SV06 | 0006 [selection](../src/graphrag/graph_retriever.py) | Eligibility precedes visible limits. [Discovery](../tests/test_authorization.py), [paired staffing](../tests/test_resource_budgets.py) | Timing channels require deployment assessment |
| SV07 | 0007 [conversation](../src/graphrag/conversation.py) | Enforce issuer and subject on every use. Revalidate focus. [Follow-up and cancellation](../tests/test_enterprise_conversation.py) | Session authentication |
| SV08 | 0007 [exchange](../src/graphrag/governance.py) | Recheck cumulative disclosure and approval before charging. [Replay](../tests/test_enterprise_conversation.py), [delayed preflight](../tests/test_conversation_audit.py) | No enterprise SDK transport |
| SV09 | 0008 [service sessions](../src/graphrag/database.py) | Separate credentials without fallback. [Routing and cleanup](../tests/test_database.py), [constraints](../tests/test_constraints.py) | Actual account privileges |
| SV10 | 0008 [binding](../src/graphrag/authorization/published.py) | Reject stale or changed generations. [Continuity](../tests/test_published_retrieval.py), [eligibility](../tests/test_publication.py) | Physical identity and sealing |
| SV11 | 0008 [controller](../src/graphrag/governed_ingestion.py) | Isolate failures, reconcile uncertain commits, rebuild on fresh generation. [Replay](../tests/test_governed_ingestion.py), [activation](../tests/test_publication_audit.py) | Durable recovery and competing controllers |
| SV12 | 0009 [journal](../src/graphrag/audit.py) | Bound admission, correlate attempts and distinguish blocked release. [Journal](../tests/test_audit.py), [conversation](../tests/test_conversation_audit.py) | Retention and tamper protection |
| SV13 | 0009 [settings](../src/graphrag/config.py) | Reject ambiguous input, preserve opt-ins and sanitize failures. [Configuration](../tests/test_config.py), [diagnostics](../tests/test_chatbot_diagnostics.py) | Secret lifecycle and source authenticity |
| SV14 | 0010 [work limits](../src/graphrag/chatbot.py) | Refuse work after expiry or exhaustion, preserve cleanup. [Budgets](../tests/test_resource_budgets.py), [measurement](../tests/test_resource_benchmarks.py) | Capacity and blocking calls |
| SV15 | 0007–10 [ownership lock](../src/graphrag/conversation.py) | Reject overlapping use and prevent journal overbooking. [Overlap](../tests/test_enterprise_conversation.py), [contention](../tests/test_audit.py) | Multi-process isolation |
| SV16 | 0005–07 [entry points](../src/graphrag/cli.py) | Reject enterprise CLI and unfiltered local dispatch in governed turns. [CLI](../tests/test_cli.py), [scoped turns](../tests/test_enterprise_conversation.py) | Host and deployment separation |

## Source decisions

The [authorization catalogue](authorization-acceptance.md) owns the exact
expected decisions. The following mapping preserves the original identifiers.

| Cases | Controls | Scope of assessment |
| --- | --- | --- |
| E1, E2, E3 | SV03–06 | Self, directory placement and narrow member roster |
| P1, P2, P3, P4 | SV03–06 | Managed fields, separate membership, named matches and loss of approval |
| D1, D2, D3 | SV02–05 | Supervision, independently approved workload and retained planning |
| H1, H2 | SV02–04 | HR field ceilings verified at policy level. HR records API DEFERRED |
| A1, A2 | SV03, SV07, SV12 | No implicit access. OPS metrics and ingestion status API DEFERRED |
| X1, X2, X3, X4 | SV01–07, SV10 | Withdrawal, directed links, stale or unknown grants, invalid graph evidence |
| X5, X6, X7, X8 | SV02–04, SV08 | External denial, date boundaries, history and account status |
| X9, X10 | SV02–04 | No finance grant or ranking operation. HR and delivery remain separate |

Production policy decisions remain pending. D01, D02, D05, D06, D07, D08, D13
and D14 govern directory and personnel scope (SV01–04, SV07). D03, D04,
D09, D10, D12 and D15 constrain commercial fields, historical and derived
products (SV03–06). D11 and D16 govern external and unknown content
(SV04, SV08). These are the defaults in the [policy](information-policy.md),
not production entitlements.

Retain the detailed [database matrix](database-governance-acceptance.md)
for SV09–11, [audit matrix](audit-acceptance.md) for SV12–13 and
[performance matrix](performance-acceptance.md) for SV14–15. The following
sections address independent projections, combined faults and multi-owner contention.
The lifecycle adapter exercises committed employee, skill and placement rows.
Other operation families use focused transaction doubles.

## Independent projections (SV01–08)

[Published requests](../tests/test_security_projections.py) exercise each of
the five subjects against every operation using explicit allowed names and
field assertions. Alice is the employee target, Atlas the project and
Engineering the department. Directory access in these fixtures requires the
independently assigned Employee role. Restricted views can be empty, for
example Clara's ownership without a roster grant. Eva receives no business
rows. In the mixed-role case Bob cannot combine HR placement and delivery
matching in one purpose.

The paired roster test fixes only the random citation nonce and compares the
entire authorized answer and every accepted outbound history. Another pair
varies client industry, unapproved clients, skill assessments and candidate
rows. Equality includes truncation and classification. Duplicate identities,
competing singleton edges and incomplete requirements are separate integrity
cases in the [authorization suite](../tests/test_authorization.py).

## Combined failures (SV05, SV07–12, SV14–16)

The [committed placement test](../tests/test_published_retrieval.py) follows
an employee through import, verification, publication, read, evidence and
answer. A fresh follow-up retains the department and removes the revoked
office. The adapter implements only fixed employee, skill and placement
projections. It does not execute Cypher.

| Cases | Injection and observable result | Evidence |
| --- | --- | --- |
| F01, F02 | Lose a skill grant or change generation on managed retry. No second business query, one denied logical read, one charged step and no focus | [Retry](../tests/test_security_failures.py) |
| F03 | Revoke the role after question completion and fill the journal. Delivery stops, the lost release event is counted and close remains possible | [Saturation](../tests/test_security_failures.py) |
| F04 | Preserve withdrawal, reset and close at capacity | [Withdrawal](../tests/test_publication_audit.py), [cleanup](../tests/test_resource_budgets.py) |
| F05 | Expire approval during preflight audit. Deny before consuming the provider step | [Preflight](../tests/test_conversation_audit.py) |
| F06 | Expire active time during schema or data retry. Stop before further work | [Deadlines](../tests/test_resource_budgets.py) |
| F07 | Revoke earlier skill access on a recoverable technology failure. No partial answer or extra charge | [Recovery](../tests/test_security_failures.py) |
| F08, F09 | Continue reading sealed content during failed import. Reconcile lost acknowledgement by publication and revision | [Committed lifecycle](../tests/test_published_retrieval.py), [lost activation](../tests/test_publication_audit.py) |
| F10 | Rebuild retired content and reauthorize previous focus on a new pin. Deny after withdrawal | [Switch and rollback](../tests/test_published_retrieval.py) |
| F11 | Reject suppressed session failures, preserve interrupts and deny partial release after withdrawal | [Session cleanup](../tests/test_published_retrieval.py), [budget exhaustion](../tests/test_resource_budgets.py) |
| F12 | Expire authority or active time during audit. Preserve completed work and record blocked delivery when capacity permits | [Audit](../tests/test_conversation_audit.py), [release](../tests/test_resource_budgets.py) |
| F13 | Expire a grant, identity, publication or processing approval during policy evaluation. Block the affected query, charge or answer | [Post-policy expiry](../tests/test_security_failures.py) |

The [conversation tests](../tests/test_enterprise_conversation.py) additionally
exercise external disclosure of restricted history, C3/C4 and unknown inputs,
local tool isolation, offline transport, owner changes, UTC expiry and cleanup.

## Operational checks (SV09–16)

[Isolation tests](../tests/test_security_isolation.py) synchronize four
conversations on separate mock sessions with one publication identity and
one journal. The employee ID and subject are shared across issuers. Each
fixture has a different published skill subset. Check every answer, charge
and request correlation, deny owner substitution, inspect structured events
and captured logs, and reject a generation change during reader cleanup.
[Controller tests](../tests/test_published_retrieval.py) pause committed
reads while another thread activates or withdraws the selection. Timeouts
guard test hangs. Ordering depends on events and barriers.

Existing [database failures](../tests/test_database.py), [provider tests](../tests/test_llm_adapters.py)
and [CLI tests](../tests/test_cli.py) cover additional secret and diagnostic
boundaries. Retain the single-process limitation and the distinction between
caller diagnostics and independently managed service logs. See the
[deployment register](enterprise-deployment-readiness.md) for all V6 gaps.
