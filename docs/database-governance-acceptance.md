# Database governance acceptance

See the [Phase 6 verification record](security-phase-6-acceptance.md) for
the reviewed candidate, final offline decision and remaining deployment work.

WP6.5 covers the synthetic, single-process integration specified by [ADR 0008](adr/0008-database-and-publication-governance.md). The [operations guide](database-governance-operations.md) describes the recovery decisions. This matrix records the guarantees exercised offline and the remaining conditions for deployment.

## Offline verification matrix

Test names below identify representative permanent cases. The linked modules include additional negative cases.

| ID | Required behavior | Enforcement | Executable evidence |
| --- | --- | --- | --- |
| G01 | Only a current compatible publication inside its validity window may serve a question. | [Eligibility](../src/graphrag/publication.py) and [binding](../src/graphrag/authorization/published.py) | [test_only_published_is_eligible and test_recheck_reads_source_before_sampling_time](../tests/test_publication.py), [test_failed_selection_prevents_graph_access](../tests/test_published_retrieval.py) |
| G02 | One question uses one immutable publication and generation. A fresh question may resolve the same subject again. | [Authorized reads](../src/graphrag/authorization/retrieval.py) and [conversation](../src/graphrag/conversation.py) | [test_change_during_read_is_terminal and test_switch_in_flight_then_rebuild_and_withdraw](../tests/test_published_retrieval.py) |
| G03 | Building, failed and verified candidates remain isolated until explicit activation. | [Controller](../src/graphrag/governed_ingestion.py) | [test_unknown_commit_replay_and_activation_reconciliation_preserve_reader_isolation](../tests/test_published_retrieval.py), [test_activation_race_and_lost_acknowledgement](../tests/test_governed_ingestion.py) |
| G04 | The controller refuses generation reuse, competing ownership and replay with pending writes. | [Reservations and seal checks](../src/graphrag/governed_ingestion.py) | [test_publish_withdraw_and_rebuild, test_no_takeover_while_writer_active and test_pending_after_unknown_commit_never_qualifies_for_replay](../tests/test_governed_ingestion.py) |
| G05 | Graph metadata cannot grant business rights. Authority, purpose and namespace must match independently. | [Policy](../src/graphrag/authorization/policy.py) and [authority contracts](../src/graphrag/authorization/contracts.py) | [test_operation_matrix](../tests/test_authorization.py), [test_combined_roles_preserve_purpose_boundaries](../tests/test_reporting_scope.py), [test_namespace_mismatch_before_business_query](../tests/test_published_retrieval.py) |
| G06 | Uncertain generation, seal, writer exclusion or selector state stops the affected question. | [Controller](../src/graphrag/governed_ingestion.py) and [session binding](../src/graphrag/authorization/published.py) | [test_physical_aliases_rejected](../tests/test_governed_ingestion.py), [test_loss_of_continuity_during_read_aborts_question and test_failed_selector_check_cannot_resume_same_question_after_recovery](../tests/test_published_retrieval.py) |
| G07 | Replay and rollback preserve source freshness. Identity, mandate, publication and processing deadlines remain independent. | [Build and activation](../src/graphrag/governed_ingestion.py), [disclosure](../src/graphrag/conversation.py) | [test_expiry_never_extended and test_lost_batch_ack_replay_and_accounting](../tests/test_governed_ingestion.py), [test_valid_remaining_sources_cannot_extend_expired_disclosure_input and test_new_publication_cannot_refresh_an_expired_mandate](../tests/test_published_retrieval.py) |
| G08 | Replay preserves mapped identities, directed relationships, multiplicity and exact property values. | [Batch ingestion](../src/graphrag/ingestion.py) and [reconciliation](../src/graphrag/reconciliation.py) | [test_reconciliation_failure_preserves_active and test_corrupt_partial_candidate_never_repaired](../tests/test_governed_ingestion.py), [relationship query tests](../tests/test_relationship_ingestion.py) |
| G09 | Invalid bindings prevent partial delivery. Control metadata stays out of model history and answers. | [Conversation](../src/graphrag/conversation.py), [evidence projection](../src/graphrag/qa_evidence.py) and [exchange](../src/graphrag/governance.py) | [test_failed_session_cannot_release_partial_answer and test_internal_binding_never_enters_disclosure_or_answer](../tests/test_published_retrieval.py), [test_partial_answer_after_recoverable_read](../tests/test_enterprise_conversation.py) |
| G10 | Enterprise operations reject raw sessions and local fallback. Service setup and cleanup failures must remain observable. | [Service connections](../src/graphrag/database.py) and [authorized reader](../src/graphrag/authorization/retrieval.py) | [test_no_fallback_to_local_or_other_service, test_governed_operations_route_to_their_own_credentials and test_suppressed_failure_cannot_signal_success](../tests/test_database.py), [test_no_raw_or_closed_session](../tests/test_published_retrieval.py), [test_scoped_turns](../tests/test_enterprise_conversation.py) |

## Scope of the evidence

The [lifecycle fixture](../tests/test_published_retrieval.py) uses the real controller, synthetic generator, ingestion and reconciliation code, authorized reader and offline conversation. A stateful adapter stores committed rows and emulates the employee anchor and skill queries. Two snapshots vary skill names while preserving subject identities. The tests check answer content, selected generation, question budget and focus across failure, replay, activation, rollback and withdrawal. Other operation families use focused transaction doubles.

Run the offline suite from the repository root in an environment with the project and test dependencies installed.

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -rs -p no:cacheprovider -m "not neo4j_live"
```

Review skips and warnings separately. A deselected live test supplies no offline evidence. The [isolated Neo4j harness](neo4j-ingestion.md#testing) exercises database behavior with explicit opt-in. Its synthetic publication fixture does not establish a production resource identity.

## Deployment verification still required

| Responsible integration | Evidence required before relying on the guarantee |
| --- | --- |
| Database administration | Demonstrate allowed and denied operations with actual schema, writer, verifier and reader accounts. Confirm candidate isolation, absence of reader writes and DDL, and no writer access to published generations. |
| Target provider | Demonstrate alias-safe physical identity, replacement detection, complete verification visibility, read-after-write consistency, irreversible sealing and transaction drain across connections, routing changes and retries. |
| Controller infrastructure | Establish durable, atomic control state and tested crash recovery, including interrupted activation and lost acknowledgements. Prevent competing controllers from claiming a resource set. |
| Data and identity owners | Establish source authenticity, identity continuity, approved reference periods, freshness limits and revocation behavior. Retain per-source evidence if combining sources. |
| Enterprise integration | Verify caller authentication, trusted clocks, actual disclosure boundaries, diagnostic handling and operational controls. Point-in-time checks cannot guarantee atomic revocation across services. |

Keep enterprise live use disabled until the applicable deployment checks and release review are complete.
