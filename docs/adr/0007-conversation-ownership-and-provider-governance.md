# ADR 0007: Conversation ownership and provider governance

**Status** Implemented for synthetic offline integration in WP6.4. Enterprise CLI and live enterprise transport remain disabled.

## Decision

A trusted Python integration constructs one `EnterpriseConversation` per owner and purpose. The identity provider must resolve the currently authenticated caller on every invocation, including after user interaction. Never supply an owner selected from a prompt or a conversation ID. The UUID is a correlation identifier only. There is no transcript service, shared conversation registry or administrative read capability.

Construction binds the exact issuer and subject from [ADR 0005](0005-identity-and-request-context.md). Each question obtains a new context and an independent question engine. Roles and employee mappings can change between questions. Owner mismatch rejects ask, reset and close. A nonblocking per-conversation lock rejects overlap, including recursive callbacks. Reset clears focus and keeps the remaining budget. Close is terminal and drops owner and integration references. These rules govern application references, without a guarantee of physical memory erasure.

Only a verified primary anchor from a completed answer can carry forward. A same-subject follow-up re-resolves that identity through [authorized retrieval](0006-information-authorization.md) before constructing model context. Departments require their scoped organization read. Secondary identities can depend on old relationships and are discarded. Ordinary questions do not replay focus. Cancellation discards the question, retaining the previous committed state and accounting for attempted requests.

## Authority and evidence

The earliest principal expiry observed during a question also bounds subsequent reads, even if a later refresh returns a longer interval. A new question obtains its own identity window. Conversation callbacks cannot supply public error messages. Integration failures cross the conversation boundary as a generic failure without a chained diagnostic. Application controls retain fixed messages for cancellation, invalid input, budget exhaustion, busy and closed conversations.

Each question pins a [publication and resource generation](0008-database-and-publication-governance.md) before constructing the turn. Recheck that pin across clarifications, provider preflight, approval lookup and final delivery. A failed pin clears focus and forbids partial answers. Retain the primary identity with its namespace and publication UUID only. A new publication in the same namespace still requires fresh resolution. Drop incompatible focus before reuse. Internal provenance binds the exact authorized request and publication UUID to the earliest applicable evidence deadline. Keep these fields out of model history and rendered answers.

The local CLI keeps its original reader and live opt-ins. Enterprise questions share target parsing, work limits, tool validation, evidence budgets and rendering, but all resolution, suggestions and eleven graph operations use the scoped reader exclusively.

The current authority source must provide cheap, read-only snapshots. At clarification, submission and final delivery, recheck caller identity, roles, employee mapping, validity and the active question's recorded mandates. A material change ends the question even when an unrelated grant changed. Refreshes cannot extend the original validity interval. This conservative comparison trades extra authority reads for simple correctness. It cannot provide stronger revocation guarantees than the authoritative sources or atomicity across external systems.

Scoped results carry an internal operation, purpose, whole-product classification and validity boundary. Narrow staffing, client, match and reporting projections retain only approved facts. A named match does not establish a raw proficiency or availability. An authorized path cannot assert global termination. No empty scoped collection proves global absence. A dedicated request such as `Approved summaries for EMP-000001?` selects the approved product without including individual assignment details. Use the same form with a project or department ID for approved staffing or skill summaries.

## Disclosure and replay

The application supplies a trusted text classifier and optional approval lookup. Unknown input stops the question. Classify user text, clarification replies and model calls used for replay. Static tool declarations and instructions are internal. Corrections and focus inherit the source classifications. Full result classification is retained even when selection drops some fields. This can withhold an otherwise distributable subset.

`OfflineScript` is a sequence of synthetic tool calls with a deterministic final citation selection. It accepts no transport or SDK client. With no destination, the script exercises internal processing of classified synthetic fixtures. A destination exercises the external policy in memory. An omitted or withdrawn approval then denies processing. No destination selects an actual provider.

Before accounting for each step, the governed exchange snapshots the outbound data and checks the accumulated classifications against the exact provider, model, deployment, purpose and current approval. Each represented class must be approved. C3, C4 and unknown classifications cannot be approved externally. Replayed calls, prior evidence and the initial context remain in scope. Denials terminate that exchange. History is released on replacement, completion or failure. Already attempted steps are never refunded.

## Consequences

The design avoids a second conversational reasoning engine and persistent storage. It adds repeated checks and conservative whole-result classifications. No general redaction engine or classification by a model is assumed. The production integrations must separately establish caller authentication, trusted classification, authoritative freshness and processing agreements. Live adapter enforcement, native provider replay verification and deployment-specific retention review are prerequisites for any future enterprise transport. Local adapter settings alone do not provide these guarantees.

See [information policy](../information-policy.md) and [offline acceptance coverage](../authorization-acceptance.md#wp64-verification).
