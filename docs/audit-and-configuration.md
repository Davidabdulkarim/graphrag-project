# Audit and configuration operations

[ADR 0009](adr/0009-audit-and-configuration-governance.md) defines the trust boundary. This is a bounded, single-process record for synthetic offline integrations. Treat snapshots, correlation IDs and configuration references as C3 operational data. Security governance must approve a specific OPS task before inspection. A platform role alone supplies no access. Keep the owner handle outside user-facing services, tools and provider inputs.

## Establish a governed integration

The [resource budgets](performance-and-resource-budgets.md) distinguish
`resource_limit` (enterprise work or active time exhausted) from `capacity`
(audit reservation unavailable). A successful question followed by a blocked
release is not evidence that the caller received the answer.

The trusted integration allocates capacity and supplies centrally assigned positive integer versions. Keep the mapping of these versions to reviewed settings and policy releases outside the journal. Record both changes and reversions with a new configuration version. A reference is an assertion, not a content hash or proof of approval.

```python
from graphrag.audit import AuditRecorder, ConfigurationReference, InMemoryAuditJournal
from graphrag.authorization import PublishedGraph
from graphrag.governed_ingestion import OfflineController

journal = InMemoryAuditJournal(capacity=10_000)
reference = ConfigurationReference(configuration_version=7, policy_version=3)
audit = AuditRecorder(journal, reference)
controller = OfflineController(
    targets, namespace=trusted_namespace, schema_version="1.0", seed=source_seed,
    lineage=trusted_lineage, clock=clock, audit=audit,
)
graph = PublishedGraph(controller, namespace=trusted_namespace, schema_version="1.0", audit=audit)
```

The example assumes independently verified targets, clock and source assertions. Both constructors require an explicit recorder. Pass the same recorder for one integration. The conversation inherits it from the graph. For standalone reads pass the context's request ID when binding the graph to correlate selection, session and retrieval. A bound request ID must match the reader context. The reader always records its own context ID.

Keep credentials, endpoints, subject mappings and configuration values outside audit events. Do not log serialized settings, Pydantic error objects or exception chains. Diagnostic logs and low-level connection factories do not constitute governed business audit. The synthetic CLI retains its existing opt-ins.

## Configuration sources and change control

| Input | Resolution and owner |
| --- | --- |
| Local database | Application YAML supplies endpoint, database and username with application defaults. Process credentials override dotenv. Local database loading excludes provider credentials. |
| Local provider | Explicit live and provider-specific approval flags precede credential use. Process overrides dotenv, then compatible YAML settings and defaults. Switching provider excludes the previous provider's model. |
| Governed database | The [service-specific environment prefix](neo4j-ingestion.md#database-access-separation) supplies all four values for the requested purpose. Provision and verify privileges independently. |
| Synthetic generator | The selected YAML file supplies the seed, reference date, schema and counts. Use YAML integers for seeds and counts. Quoted numbers, floats and booleans in those fields are rejected. |
| Access and processing policy | Trusted Python integrations supply current identity, authority, namespace, classification and approval. The policy owner controls the policy version. No model or prompt overrides these decisions. |

Both YAML loaders reject duplicate explicit settings including nested keys. An explicit setting can override a merged default. Empty application YAML retains its defaults. Synthetic configuration requires a mapping with the required fields. Source parsing uses fixed labels for diagnostics. Validation errors may identify field names. Keep detailed diagnostic objects within the trusted process.

Before a change, review the effective inputs, run the focused acceptance tests, approve the revision pair and prepare a fresh integration. Do not replace a recorder, clock or policy source inside a running question. Stop admission and drain or cancel outstanding questions before cutover. Changing generator identity or losing controller state requires the [publication recovery procedure](database-governance-operations.md). Never attach a second controller to an owned resource set. A rollback of settings grants no right to reuse expired data, decisions or handles.

## Inspect and recover

1. In the approved operator context, inspect `journal.snapshot()` and `journal.lost`. Use a quiescent snapshot for incident review. A snapshot contains completed scopes in completion order. An outer question may follow all its child operations. Timestamps are UTC reservation times from the host, independent of the test clock used for eligibility.
2. Correlate by conversation, request and publication IDs. An identity failure before context creation can lack a request ID. A standalone binding can lack conversation identity. There is no cross-conversation actor identifier. A read records the final logical decision across managed retries. A successful preflight authorizes consideration of one offline step. Check the step outcome separately.
3. For an import, pair the build, replay or rebuild with verification and the controller's attempt history. Cancelled verification means the build stopped before verification. A failed build may contain committed batches. For activation uncertainty reconcile the ID at the original expected revision. A successful reconciliation records CONFIRMED, UNCHANGED or CONFLICT as its reason. Follow the [recovery guide](database-governance-operations.md) before further writes.
4. A successful or partial question means the answer was prepared. An additional `release_blocked` event means a final check prevented return after an otherwise completed operation. These records cannot prove receipt by a user or an external provider.
5. On `AuditUnavailable`, a rising loss counter or missing required records, stop admitting sensitive work. Public conversation errors remain generic. Investigate capacity and in-flight work through the trusted owner. The journal counts failed reservations, including unrecorded protected actions. It never evicts or resets events. Close, reset, withdrawal, reconciliation and late-release denial can continue with loss accounting. Caller authentication and revision checks still apply.
6. Retain the old journal in the approved environment for review. Restart with an adequately provisioned new journal only through a controlled integration change. Do not clear records, invent missing outcomes or retry an uncertain operation solely because an event is absent. If the controller is lost, quarantine previous resources and follow the process-loss procedure.

The example capacity is illustrative. Include nested operations, retries of logical requests and aborted work in sizing. This implementation supplies no durable retention, export service, deletion policy, tamper evidence, actor attribution across conversations or protection from code with arbitrary process access. Establish these controls and independent assurance before production use.
