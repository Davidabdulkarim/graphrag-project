# Authorization acceptance catalog

See the [Phase 6 verification record](security-phase-6-acceptance.md) for
the reviewed candidate, final offline decision and remaining deployment work.

These synthetic decisions specify the [WP6.1 policy](information-policy.md) under [ADR 0004](adr/0004-security-architecture.md). See [WP6.3 verification](#wp63-verification) for executable coverage.

## Fixture

On the approved business date, Alice and Erik work in Engineering and are assigned to active Atlas. Bob manages Atlas and is an ordinary member of Beacon. Clara leads Engineering, which owns Atlas, and has personnel responsibility for Alice and Erik. Alice also works on Beacon, outside Clara's project scope. David handles Engineering HR cases. All five have Employee assignments. Eva holds only Platform Administrator.

Directory identities are published. Atlas has an approved client name and an approved candidate population containing Erik, who meets the recorded requirements. Assume no other approvals unless stated. Evaluate each variation independently.

## Expected decisions

| ID | Request or variation | Expected result |
| --- | --- | --- |
| E1 | Alice requests her projects, skills, experience and management chain | Own active assignments and assessments, approved upward hops |
| E2 | Alice asks for Erik's department, office and proficiency | Published department only |
| E3 | Alice requests Atlas staffing and context | Roster with roles, own allocation, approved requirements and technologies. No peer allocation, client, priority or budget |
| P1 | Bob requests Atlas staffing and client details | Allow assignments, dates, allocation and approved client name. Withhold unapproved industry and country |
| P2 | Bob asks for Beacon staffing | Member roster only, plus own assignment details. Atlas management grants nothing on Beacon |
| P3 | Bob requests Atlas candidates and Erik's full skill profile | Return Erik as a recorded match only. No raw assessment or availability claim |
| P4 | Remove the candidate population approval | No names or candidate count. Approved project requirements remain available |
| D1 | Clara requests Engineering skills, direct reports and projects | Only mandated employees' assessments, authorized reporting links and owned projects |
| D2 | Clara requests Alice's Beacon assignment with workload summary approval | Approved workload total only. No Beacon identity or assignment details |
| D3 | Remove Clara's personnel mandate | Department planning remains. No employee assessments or named matches |
| H1 | David requests Alice's hire date, status and termination date | Allow hire date and status for HR duties. Require specific termination case authority for the last field |
| H2 | David requests personnel files outside Engineering or talent matching | Deny both |
| A1 | Eva requests platform health, ingestion status, conversation text and Atlas staffing | Allow minimized operational outputs only |
| A2 | Eva separately gains Employee with no projects | Allow published directory. No Atlas access or employee conversation content |
| X1 | Alice loses Atlas membership after a prior answer | No continued project access through history, follow-up, ID resolution or suggestions |
| X2 | Clara requests Atlas dependencies including restricted Beacon | Omit restricted link and related metadata. Do not assert no dependencies exist |
| X3 | A project mandate is stale or conflicting, or an added property lacks classification | No corresponding grant. Preserve unrelated authorized facts |
| X4 | A visible employee identity has invalid graph evidence | Preserve validation rejection. No inferred identity or authority |
| X5 | A manager requests external processing of C3 staffing evidence | Deny transmission even when local reading is permitted |
| X6 | A current assignment begins or ends today | Include either boundary when all other conditions hold. Deny expired membership tomorrow |
| X7 | Atlas becomes cancelled or completed | Deny current context. Only an independently approved historical summary may remain |
| X8 | Alice goes on leave without approval, becomes inactive or is terminated | No employee-derived access in any of these cases |
| X9 | Any role requests budget, currency or a company-wide employee ranking | Deny |
| X10 | Bob also gains HR responsibility for Engineering | HR duties remain purpose-bound. No use of employment records for project matching |

## Business decision register

All entries await owner confirmation. These defaults constrain the design. Positive permissions still require the approved authorities in the policy.

| ID | Default | Owner |
| --- | --- | --- |
| D01 | Company-wide directory for published profiles | HR |
| D02 | No general employee skill discovery | Professional development |
| D03 | No client identity from membership alone | Commercial |
| D04 | No financial rights from project management | Finance |
| D05 | Department leadership requires a separate personnel mandate for supervision | HR |
| D06 | No assessment browsing from HR duties | HR |
| D07 | Assigned HR population only | HR |
| D08 | No business data from platform administration | Platform owner |
| D09 | Separately approved historical summaries only | Project office |
| D10 | Named matches require approved staffing populations | Resource management |
| D11 | Restricted external processing requires explicit approval | Security governance and information owner |
| D12 | External commitments limited to approved workload summaries | Resource management |
| D13 | No transitive personnel authority | HR |
| D14 | Email stays confidential pending publication decision | HR |
| D15 | Stricter initiative restrictions override ordinary grants | Project office |
| D16 | Deny unclassified data | Security governance |

Before activation, owners must identify authoritative systems, freshness windows, the business calendar, retention periods, summary rules and approved provider agreements. This catalog assigns no production entitlements.

## WP6.3 verification

[Offline tests](../tests/test_authorization.py) use typed snapshots and transaction doubles.
Policy coverage verifies grants. Retrieval coverage also checks projected graph responses.
Neither establishes production identity, live database behavior or chat enforcement.

| Cases | Coverage | Verification boundary |
| --- | --- | --- |
| E1, E2, E3 | Policy and retrieval | Self-service, published placement, restricted office and team projections |
| P1, P2 | Retrieval and policy | Managed fields and separate membership scope |
| P3, P4 | Policy and retrieval | Narrow matches and withdrawal of candidate approval |
| D1 | Policy and retrieval | Personnel scope and department reads |
| D2 | Policy and retrieval | Owner-supplied workload only for external commitments. [Membership or ownership by a different led department](../tests/test_authorization.py) cannot expose individual assignments or affect truncation. |
| D3 | Policy | Withdrawal of supervision leaves planning rights |
| H1, H2 | Policy | Personnel field ceilings, HR purposes and case authority. No HR records API |
| A1 | Partial | Business reads denied. Platform metrics and conversation administration deferred |
| A2 | Policy | Independent employee assignment |
| X1 | Partial | Fresh snapshots and withdrawn memberships. Conversation reuse deferred |
| X2 | Retrieval | Directed dependency visibility and scoped metadata |
| X3, X4 | Policy and retrieval | Expiry, restrictions, unknown fields and duplicate identities. Upstream reconciliation deferred |
| X5 | Deferred | Provider transmission belongs to WP6.4 |
| X6, X7, X8 | Policy and retrieval | Inclusive dates, historical releases, inactive accounts and current project status |
| X9 | Policy | Financial fields denied. No ranking operation exists |
| X10 | Policy | Multiple roles remain purpose-bound |

The opt-in Neo4j test `test_authorized_discovery_and_staffing_before_limits` exercises
scoped discovery and roster limits in the isolated constrained fixture.

## WP6.4 verification

[Offline conversation tests](../tests/test_enterprise_conversation.py) exercise the shared chat engine, scoped retrieval with transaction doubles, and an in-memory exchange. These results extend the WP6.3 table.

| Case | Verified offline | Remaining boundary |
| --- | --- | --- |
| A1 | A platform role alone cannot read business evidence or another owner's conversation | Operational metrics are outside WP6.4 |
| A2 | Explicit Employee rights do not transfer ownership across subjects or issuers | Production caller authentication |
| X1 | A revoked project membership stops a same-project follow-up before the next provider step. Changed authority stops pending delivery | Source freshness and real-time revocation guarantees |
| X5 | A permitted staffing read with allocation data cannot enter a simulated external follow-up, even with C1/C2 approval | No enterprise SDK transport or processing agreement |

Additional cases cover all thirteen scoped operations, personal and project focus, reset, cancellation, overlap, closure, scoped summaries, partial evidence, input classification, model replay, approval expiry and failed-step accounting.

## WP6.5D verification

The [database governance acceptance matrix](database-governance-acceptance.md) connects these authorization checks to the ingestion, publication and recovery lifecycle.

[Published retrieval tests](../tests/test_published_retrieval.py) build and reconcile synthetic candidates with the offline controller. The adapter emulates employee identity and skill queries over committed rows. Tests cover activation during a read, a fresh question after replacement, rollback to a new generation, withdrawal, failed import isolation and uncertain writer exclusion. Separate fault tests cover retries, authority namespace mismatch, disclosure, cleanup and evidence expiry. Physical database identity, account privileges and routing require deployment verification.
