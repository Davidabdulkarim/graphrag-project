# ADR 0008 — Database responsibilities and graph publication

**Status** Accepted architecture. WP6.5A implements the [offline metadata and eligibility contract](../../src/graphrag/publication.py). WP6.5B adds [purpose-specific service connections](../neo4j-ingestion.md#database-access-separation). WP6.5C implements [governed ingestion and selection](../../src/graphrag/governed_ingestion.py) in a single offline controller. WP6.5D binds [authorized retrieval](../../src/graphrag/authorization/published.py) to that controller. Deployment isolation, live target adapters and durable storage remain pending.

WP6.5E adds the [offline acceptance matrix](../database-governance-acceptance.md) and [operating procedures](../database-governance-operations.md). A failed publication check invalidates the question binding even if the selector later recovers. This question-local decision leaves control state unchanged. A new question requires fresh eligibility and a trusted assertion of uninterrupted physical continuity.

## Decision

Build each governed dataset in an isolated candidate database or instance. Activate it only after exact reconciliation and removal of writer access. Readers resolve an immutable target through a trusted publication controller. Keep local synthetic development separate.

[Graph identity](0001-graph-identity.md), [batch replay](0002-batched-transactions-and-replay.md) and [property replacement](0003-property-snapshot-semantics.md) still apply. A successful batch confirms only that batch. Matching records receive complete property replacements and omitted records survive. An in-place refresh could therefore leave an old manager attached to an updated employee. A readiness flag alone cannot protect a reader already using that graph. Adding versions to every graph key would change existing constraints and traversal semantics. Isolated targets preserve those contracts at the cost of storage and operational coordination.

## Responsibility boundaries

| Trusted responsibility | Required capabilities | Boundary |
| --- | --- | --- |
| Schema administrator | Provision isolated targets and install identity constraints | No routine ingestion or retrieval |
| Ingestion writer | Inspect required constraints, read endpoints and merge candidate records | One exclusively owned candidate, no DDL or activation |
| Publication controller | Verify candidate content read-only, maintain activation and retirement records | No business record writes or user grants |
| Retrieval reader | Inspect required constraints and read the selected published target | No candidate access, writes, DDL or activation |

Use separate service credentials and enforce privileges in the deployment. Read transaction routing alone cannot enforce privilege separation. Keep privileged infrastructure administration separately controlled. A database account never establishes a business principal. Apply [information authorization](0006-information-authorization.md) independently to every governed request.

## Ownership and freshness

| Decision or evidence | Accountable source | Consumer obligation |
| --- | --- | --- |
| Identity, account status, employee mapping and roles | Identity management with HR for employee mapping | Recheck principal validity and binding |
| Effective mandates, approved edges, purposes and disclosure scope | [Business authorities by scope](../information-policy.md#scopes-and-accountable-sources) | Obtain current authority independently of graph relationships |
| Business records and source observation times | Approved source owners for each included domain | Publish a read projection within every contributing owner's freshness limit |
| Synthetic business records | Validated prepared generator output | Preserve exact input for replay and declare the identity namespace |
| Eligible target and verification evidence | Trusted publication controller | Resolve the active binding on each check and deny uncertain state |

The graph supplies evidence. Model output, recorded reporting lines and publication metadata cannot grant access. No live source integrations or production freshness windows are assumed.

**Policy freshness.** Preserve the principal and mandate checks from ADRs 0005–0007. The authority source bounds each grant by source expiry, relevant membership changes and business-day rollover in the owner's calendar. Refresh cannot extend the active question's original decision. A new publication cannot refresh a grant.

**Business-data freshness.** The source owner supplies the observation instant and an explicit deadline. For a combined snapshot use the oldest contributing observation and the earliest applicable deadline, retaining per-source evidence with the controller. Import, verification, activation and replay cannot restart that window. The business reference date describes represented data in the owner's calendar. It need not equal the UTC observation date or the current policy business date. The owner must approve the represented period for the intended use.

Use timezone-aware instants normalized to UTC. The eligible interval is `[published_at, valid_until)`. Enforce the earliest applicable principal, authority, publication and processing-approval deadline at disclosure. A valid policy cannot compensate for expired data or vice versa.

## Binding contract

The controller assigns a unique nonzero UUID per build. Never reuse it for a different build or activation. A target ID is an opaque key in a trusted registry. Bind it permanently to one physical target generation. Never accept a URI, credential, tool argument or question text as a selector. Namespace, target ID and schema version are case-sensitive ASCII tokens beginning with an alphanumeric character and continuing with alphanumerics, dots, underscores or hyphens. These restrictions apply only to control metadata. Existing business IDs retain their exact spelling.

The namespace identifies a stable mapping from business IDs to business subjects. The authority integration supplies the expected namespace independently of publication metadata. A changed synthetic seed requires a different namespace. Even with the same seed, require evidence of identity continuity before reusing a namespace across changed inputs. Reject uncertain mappings. The reader supplies the supported graph schema version independently of generator configuration.

`input_sha256` is the lowercase hexadecimal SHA-256 digest of canonical validated business records, including mapped identities, directed endpoints, types and serialized properties in deterministic order. The digest supports replay equality. Source authenticity and stored graph completeness require separate verification. WP6.5C owns canonical encoding, reconciliation and process-local evidence. A verification timestamp records the controller's assertion only.

`PublicationSource.current()` must return the authoritative active snapshot or report absence or failure. It must support repeated read-only calls. Never substitute cached last-known-good state on uncertainty. `require_publication` validates the snapshot and samples the trusted clock after lookup. It rejects incompatible or ineligible bindings with a generic `PublicationError`. Supply the first returned snapshot as `pinned` for every subsequent check in the same question. Any field change invalidates that pin, including a deadline extension under the same ID.

The trusted source must resolve the registered resource generation for the selected publication and verify seal and writer exclusion on each current lookup. Its reader must independently establish the opened generation and keep the session on that generation through routing and managed retries. Echoing a requested UUID or comparing connection strings cannot establish physical identity.

Use the same binding for schema verification and every operation. Recheck on managed retries, after acquisition and transaction completion, around classification, on session exit and at [conversation disclosure boundaries](0007-conversation-ownership-and-provider-governance.md). Discard question evidence on denial. Reauthorize retained focus on later questions and clear it across namespace changes. A point-in-time check cannot provide atomic revocation across external systems.

## Lifecycle and recovery

| State | Controller obligation |
| --- | --- |
| BUILDING | Start with an empty business graph, verified schema and one writer. Keep the candidate inaccessible to readers. |
| VERIFYING | Stop writes and compare exact stored identities, labels, properties, directed edges and multiplicities with prepared input. Reject missing or extra records. |
| VERIFIED | Record successful verification at or after observation. Keep isolated pending activation. Expired candidates cannot activate. |
| PUBLISHED | Confirm writer exclusion and atomically select the verified target before expiry. Only the current eligible selection may serve reads. |
| FAILED | Quarantine a failed candidate. Clear any eligibility timestamps and retain failure history separately. |
| RETIRED | Withdraw a previously published build and preserve its original timestamps. Deny new and pinned reads. |

Normal progression is BUILDING → VERIFYING → VERIFIED → PUBLISHED → RETIRED. A pre-activation failure can move a candidate to FAILED. Metadata validation checks a single snapshot. The offline controller serializes reservations and selection changes. A production adapter must persist selection, reservations, revisions and evidence together and establish recovery after crashes. Process loss invalidates the offline controller's authority. Never infer ownership or rebuild its active selection from the remaining graph.

On partial writes or lost commit acknowledgement, preserve confirmed counts and treat the uncertain batch as unknown. Resume FAILED → BUILDING only after resolving the cause and confirming exclusive ownership, identical target, namespace, schema, reference date, source window and input digest. Replay the entire input sequentially and repeat verification. Otherwise start a clean isolated build. Never repair a published graph in place.

An uncertain activation requires reconciliation against the authoritative selector before retry or recovery. A lost caller acknowledgement alone does not invalidate a known selection. Deny reads while the selector itself is uncertain. A failed candidate leaves the previous selection usable only while independently eligible.

RETIRED is terminal. Rollback in WP6.5C rebuilds the exact earlier content on a new empty generation under a new publication ID, retaining the original source window. Direct read-only reuse of an old generation would require proof of uninterrupted immutability and fresh reconciliation. It remains deferred. Never revive a retired pin or extend the source deadline.

## Physical ownership and selection

The trusted resource provider supplies a stable generation identity across all aliases and a new identity for every replacement. Neither endpoint text nor a caller-selected UUID proves physical identity. Register one controller per isolated resource set. A provider must refuse stale handles and bind each operation to its registered generation for its entire lifetime. Check physical identity at the resource boundary even after registration.

There is no takeover or lease expiry. The writer must exclude competing writers, close its resources and establish that no pending transaction can commit later. The provider then seals the generation irreversibly before verification. A check of a process lock or the last session's close result alone cannot establish this. Loss of seal assurance before activation invalidates verification. No published or retired generation can be reopened for writes.

Selection uses a monotonically increasing revision even across withdrawal. This rejects stale requests after an intervening publish and withdrawal leave the selection empty again. The selection revision is independent of relationship revision and publication identity. See the [operating contract](../neo4j-ingestion.md#governed-candidates) and [offline fault tests](../../tests/test_governed_ingestion.py).
