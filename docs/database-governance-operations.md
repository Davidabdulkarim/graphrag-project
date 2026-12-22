# Operating the offline publication controller

Use this guide with the [governed candidate API](neo4j-ingestion.md#governed-candidates) and [ADR 0008](adr/0008-database-and-publication-governance.md). The controller holds state in one process. It cannot provision targets, terminate database transactions, establish physical isolation or recover lost control state. The local CLI operates outside this contract.

## Establish the baseline

Provision the shared [audit recorder and configuration reference](audit-and-configuration.md) before constructing the controller. Check audit health before publication changes.

1. Obtain the approved source snapshot, complete expected counts, namespace, lineage, seed, schema version, business reference date, observation time and exclusive deadline. Retain the exact source for replay. A digest supports comparison but cannot recover the input.
2. Confirm exclusive control of a fresh target generation, installed identity constraints, complete visibility for verification and separate writer and reader access. See the [database responsibilities](neo4j-ingestion.md#database-access-separation). If these conditions cannot be established, stop before import.
3. Save `prior = controller.selection()` and retain its revision with the intended change. Record the candidate ID when available. Keep operational identifiers and failure diagnostics in trusted operator records. Exclude credentials, raw driver errors and business payloads from shared reports.
4. Build and verify the candidate. Keep the existing selection unchanged until an explicit activation succeeds. Compare verification evidence against the intended source and target. Use the original expected revision for activation.

## Decide whether reads can continue

| Observation | Action | Condition for resuming |
| --- | --- | --- |
| Candidate failure while another publication is active | Isolate the candidate. Leave the selector unchanged. | A new question independently passes all checks on the active publication. |
| No selection, expired publication or unavailable selector | Abort the question and discard its evidence. Never serve a cached result or use local retrieval. | Resolve an eligible selection and obtain a fresh binding, identity and authority decision. Expired data needs a fresh approved source window. |
| Temporary lookup failure | Check selector availability and obtain independent confirmation of continuous ownership, generation, seal and writer exclusion. | Start a new question only after that confirmation. A successful connection alone is insufficient. |
| Generation mismatch, broken seal or possible pending writer | Stop access to the affected resource. If the selection is known and still affected, withdraw it at its reviewed revision. Quarantine the generation and resolve outstanding transactions externally. | If continuity was broken or cannot be proved, build on a fresh isolated generation and activate separately. Never restore eligibility by resetting a flag. |
| Changed mandate, identity or processing approval | Stop the affected use. Leave the database selection alone. | Reauthorize a new question against the current sources. A data refresh cannot extend a mandate. |

`selection()` describes control state, including expired selections. `current()` checks the physical binding but does not decide freshness. Use [PublishedGraph](neo4j-retrieval.md#authorized-python-retrieval) for authorized reads. A failed question cannot continue after a failed publication check. Read failures do not mutate the controller's selection.

## Recover an import

Inspect `BuildError.stage`, `publication_id`, `confirmed`, `ingestion` and `retryable`. For a reserved build, use `controller.publication(id)` and `controller.attempts(id)` to review state and completed attempts. A successful batch confirms only that batch. Never add creation counts across attempts.

| Observation | Permitted action | Stop condition |
| --- | --- | --- |
| Preflight or reservation failed without a build ID | Correct invalid input or inspect the existing reservation. Start a new build only after ownership is clear. | No replay without an existing eligible failed build. Never take over a busy writer. |
| Schema failure | Have the schema administrator correct the constraints. Confirm exclusive access and retry eligibility. | An initial schema failure confers no right to reuse a nonempty target. |
| Partial write or lost commit acknowledgement | Preserve confirmed progress. Treat the uncertain batch as unknown. Resolve the cause and confirm that all writers have drained. | An unresolved transaction, changed source or uncertain ownership blocks replay. |
| Cleanup, sealing, content or verification failure | Quarantine the failed target. Preserve evidence and investigate schema, visibility and unexpected rows. | Do not activate, edit the graph in place or bypass reconciliation. Use a fresh target when replay is disallowed. |
| Expiry before activation | Obtain a newly approved source snapshot and build on a fresh generation. | Do not extend timestamps on the old build, even if its digest matches. |

When the controller reports a retryable failure and all prerequisites hold, call `replay_candidate(id, dataset, spec, expected_counts=counts)` with the original input and specification. Replay checks emptiness or an exact subset of the expected records, then replays the complete input sequentially. A retryable result permits an attempt, never activation. Require a new successful reconciliation and a VERIFIED candidate. If the active revision changed during recovery, review the competing decision before any activation.

## Resolve an uncertain activation

For the offline controller call `controller.reconcile_activation(id, expected_revision=prior.revision)` on the same authoritative controller. Do not retry activation merely because a response was lost.

For the [durable controller](adr/0013-durable-publication.md), generate a fresh
`attempt_id = uuid4()` and persist it with the original selector revision,
namespace and candidate ID in the trusted operator record **before** calling
`controller.activate(id, expected_revision=prior.revision, attempt_id=attempt_id)`.
On uncertainty call `controller.reconcile_activation(id, expected_revision=prior.revision, attempt_id=attempt_id)`
with that exact record. Stop if it is missing. A different attempt can
select the same publication. Wait for in-flight work to finish before
considering a retry. Each approved new activation requires a new UUID.

| Outcome | Interpretation and next step |
| --- | --- |
| CONFIRMED | The intended ID is selected at the next revision. Avoid double activation. Check read eligibility separately. |
| UNCHANGED | The prior revision remains and the candidate is VERIFIED. Recheck approval, continuity and freshness before an explicit retry at the original revision. |
| CONFLICT | Inspect the current revision, selection and candidate state. Do not overwrite another decision. A conflict alone cannot establish whether the candidate was briefly active. |
| No authoritative result | Stop publication changes and governed reads until the selector and continuity can be established. |

## Withdraw or roll back

1. Review the current selection. Use `withdraw(expected_revision=...)` when the selected data must stop serving immediately. Withdrawal increments the revision and leaves no selection. A planned replacement can activate directly over a still-eligible selection.
2. For rollback, confirm the desired publication is RETIRED and its original source window is still valid. Call `rebuild_retired(id, new_target_id, dataset, expected_counts=counts)` with its exact original input and a new empty generation. A different digest or expired source blocks rollback.
3. Verify the new ID, target, digest and retained source deadline. Activate using the revision reviewed for this change. Check eligibility and a fresh authorized read. The retired generation stays retired. Never continue a question pinned to the former selection.

## Loss of controller state or subject continuity

**Process loss.** Stop governed access. Quarantine earlier resources and resolve writer ownership outside the process. Do not infer publication state from stored business records, reconstruct a revision from memory or adopt existing generations into a replacement controller. The offline recovery path is a new isolated resource set and a fresh approved build after ownership has been established. Durable recovery remains a deployment requirement.

**Namespace change.** Obtain source-owner approval for the new identity mapping. A changed seed requires a distinct namespace. Provision a separate stream and configure the expected reader namespace and authority mappings independently. Start a new conversation without carrying focus or evidence across namespaces. Do not translate old grants by matching business ID strings.

See the [acceptance matrix](database-governance-acceptance.md) for executable examples and deployment checks.
