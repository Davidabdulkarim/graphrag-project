# ADR 0006: Information authorization and retrieval enforcement

**Status** Implemented for trusted Python callers in WP6.3. The offline enterprise conversation uses publication-bound retrieval as of WP6.5D. Live enterprise chat remains disabled.

## Decision

[ADR 0004](0004-security-architecture.md) defines independent business grants. [ADR 0005](0005-identity-and-request-context.md) establishes the request identity. Bind one `AuthorizedGraphRetriever` to an enterprise context, trusted purpose, authority source and [publication-bound session](0008-database-and-publication-governance.md). The binding supplies the clock. The authority must assert the business identity namespace for each snapshot. Never derive those inputs from question text or tools. Python object construction does not authenticate a user.

A pure `authorize(context, request, facts, now=...)` decision supplies the eligible population and projections. A snapshot belongs to one issuer/subject and purpose. Collaboration uses an explicit Employee assignment. Delivery, personnel management and HR activate the matching additional mandate and preserve separately granted Employee capabilities. Platform administration alone grants no business reads. Self-service needs a verified employee mapping. Missing population membership means no grant.

The source is responsible for current, conflict-free facts from the [policy owners](../information-policy.md). Supply only effective mandates, published directory and catalog entries, approved edges, and active/planned current projects. Exclude stale, conflicting and unapproved grants individually. Withhold an entire snapshot if its binding or freshness cannot be established. Bound its validity by the earliest source expiry, change in membership or business-day rollover. Snapshot timestamps are UTC instants with exclusive expiry. The business date uses the owner's calendar and inclusive assignment dates. No live authority adapter is provided.

Each managed read attempt obtains a fresh snapshot and rechecks validity before returning. Use a fast, read-only snapshot provider suitable for retries. No cross-request policy cache is maintained. A snapshot cannot promise instantaneous revocation during a transaction. The integration owns freshness and must never reuse results as proof of continuing authority.

Before any authorized retrieval, verify the uniqueness constraints for every mapped entity identity using read-only schema access. Missing or mismatched constraints deny enterprise retrieval before authority lookup or graph-data reads. Provision constraints separately; the enterprise database role must not have permission to remove them. Application-level duplicate identity checks remain defense in depth.

## Enforcement

| Operation group | Decision and projection |
| --- | --- |
| Exact ID, full name and suggestions | Same visible identities. Parameterized ID population precedes the physical name scan cap. Retain all rows of an eligible ID for duplicate checks. |
| Employee projects, skills, technologies | Current authorized assignments or self/mandated assessments. Restrict skill and technology endpoints to the published catalog. |
| Staffing | Members see employee summaries and roles, plus their own allocation and dates. Project managers see assignment details on managed projects. Department ownership alone supplies no roster. |
| Dependencies and project context | Require both visible projects and the directed dependency. Project priority requires a management mandate. Client fields require project-specific approval. |
| Chain and direct reports | Validate unique, acyclic hops. A non-self chain can end with a published outside manager. Do not expose a global termination reason. Reports require a supervised or HR population. |
| Employee and department organization | Validate singleton cardinality before projection. Publish only eligible placement, offices, leadership, members and projects. |
| Recorded skill coverage | Require all validated requirements to be visible. Intersect approved candidates with published identities and, for departmental planning, the supervised population. Release only matching employee summaries. |

The local and scoped paths share private transaction readers and semantic validators. Select eligible collections before user-visible sorting, top-k selection and truncation. Preserve broader checks for physical identity, competing edges and complete skill qualification. An incomplete requirement set cannot establish a match. Physical validation budgets remain independent of response caps.

Every result is scoped. No global issues or rejection counts cross the boundary. Truncation describes additional eligible records only. A missing visible fact never proves global absence. Do not serialize internal decisions or raw evidence. The scoped wrapper is not a chatbot evidence payload.

The authority source can supply separately approved, already computed information products. Workload is an allocation percentage over the owner's planning period. Department staffing and per-skill distributions are approved counts. History contains only retained project ID, name and recorded status. Both an explicit product approval and a typed value for the same anchor are required. The source must certify the population, period, aggregation rules and retention before supplying a product. The retriever never infers totals from capped collections or grants access to source assignments. Without approved rules, omit the product.

## Alternatives and consequences

A final filter on local results cannot recover eligible rows omitted by a global cap. A second query engine would duplicate graph validation. Shared selection hooks retain the local API and use narrow output types for partial facts. Some reads still expand and validate the full neighborhood inside the trusted process. This design controls disclosure, not database-level isolation or total database work. Large directory lists and high-degree neighborhoods require measurement before deployment.

No CLI, IdP, LLM transmission, conversation state, ingestion permissions or database privileges change. Only trusted application code should own the driver, authority source and choice of API. The unfiltered local API remains available for synthetic development. See [acceptance coverage](../authorization-acceptance.md#wp63-verification).
