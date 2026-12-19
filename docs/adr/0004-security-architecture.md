# ADR 0004: Security architecture and information classification

**Status:** Proposed business policy for WP6.1. No runtime enforcement is implied.

## Context

At revision `0abd083`, the [retrieval contracts](../neo4j-retrieval.md) describe a local application using a completed Dataset 1 import. They distinguish evidence quality, question targets and graph identity. Those concepts answer different questions from who may learn a fact. For example, a valid project assignment can support a roster entry without authorizing the disclosure of allocation.

[Replay](0002-batched-transactions-and-replay.md) and [property replacement](0003-property-snapshot-semantics.md) can leave earlier records present. A stored relationship alone cannot certify a current entitlement.

## Decision

Use roles for business capabilities, relationships for resource scope and attributes for effective dates, purpose and classification. Apply [least privilege and default denial](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html) to the [policy matrices](../information-policy.md). The [acceptance catalog](../authorization-acceptance.md) records decisions still requiring business approval.

| Role | Mandate | Boundary |
| --- | --- | --- |
| Employee | Self-service, published directory and collaboration | Current assignments only |
| Project Manager | Delivery and staffing | Named managed projects, no general personnel or financial authority |
| Department Manager | Department planning and separately mandated personnel management | Ownership and supervision are distinct |
| HR Specialist (HR) | Personnel administration | Assigned population and authorized purpose |
| Platform Administrator (Administrator) | Technical operations | No implicit business access or conversation content |

Roles are independent. An Employee assignment supplies the ordinary baseline for managers and HR in the examples. A technical operator may separately hold Employee. Evaluate each grant as a complete combination of role, action, resource, purpose and permitted fields. Combine only complete grants. A manager of A who works on B has ordinary membership rights on B. Explicit restrictions override grants for the affected fact.

## Decision order

1. Require a current authenticated principal and authoritative role assignments. Use the approved identity mapping for employee-relative decisions. Never derive authority from a prompt, job title, business ID or model output.
2. Establish the operation, resource, purpose and current scope from the policy owners' approved sources. Missing, stale, conflicting or ambiguous authority supplies no grant. An unknown classification or undefined action is denied.
3. Require an applicable operation grant and an approved projection for each fact, including endpoints, edge, properties and evidence. Apply any stricter resource restrictions. A separate derived product requires its own grant.
4. Retain the existing evidence validity rules. Describe only the authorized population. Reassess reused conversational facts under current authority. Evaluate external processing independently of the user's read permission.

## Alternatives and consequences

Global roles alone cannot distinguish managed projects from other assignments. Per-project roles duplicate membership administration. Graph-only decisions depend on publication freshness and cannot express all purposes. Start with one application policy specification. Reconsider a shared policy service if multiple independently deployed applications need consistent decisions.

Scoped results require more acceptance examples and may reduce discovery. A published professional profile or a financial mandate would require a separate decision. Platform operations and underlying infrastructure privileges require separate oversight. This ADR grants no graph writes, raw database access, identity administration or emergency access. It changes no API, schema, deployment or provider setting.
