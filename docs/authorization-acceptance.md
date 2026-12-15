# Authorization acceptance catalog

These synthetic decisions specify the [WP6.1 policy](information-policy.md) under [ADR 0004](adr/0004-security-architecture.md). They are review examples, not executed tests.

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
