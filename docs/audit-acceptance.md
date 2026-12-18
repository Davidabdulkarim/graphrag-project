# WP6.6 offline acceptance

See the [Phase 6 verification record](security-phase-6-acceptance.md) for
the reviewed candidate, final offline decision and remaining deployment work.

Use the [operating guide](audit-and-configuration.md) and [ADR 0009](adr/0009-audit-and-configuration-governance.md) to interpret the following evidence.

| Control | Required behavior | Permanent coverage |
| --- | --- | --- |
| A1 | Reject malformed types, timestamps, UUIDs, revisions, unknown fields and cross-domain fields. Keep version references and completed records immutable. | [Audit contracts](../tests/test_audit.py) |
| A2 | Reserve before effects, bound concurrent admission, preserve caller failures and never evict existing events. | [Journal and contention](../tests/test_audit.py), [capacity and withdrawal](../tests/test_publication_audit.py) |
| B1 | Reject explicit duplicate keys, malformed YAML and ambiguous integer inputs. Preserve supported merge behavior. | [Application settings](../tests/test_config.py), [synthetic settings](../tests/test_synthetic_data_schema.py) |
| B2 | Preserve provider opt-ins, source precedence, separate credentials and fixed operational diagnostics. | [Configuration](../tests/test_config.py), [service connections](../tests/test_database.py), [CLI boundaries](../tests/test_cli.py) |
| C1 | Correlate question, disclosure, step and scoped read without serializing business values. Deny unauditable retrieval before authority lookup. | [Conversation audit](../tests/test_conversation_audit.py) |
| C2 | Distinguish cancellation, ownership denial, partial completion and failed preflight. Revalidate expiry and publication before release. | [Audit fault injection](../tests/test_conversation_audit.py), [conversation](../tests/test_enterprise_conversation.py), [publication binding](../tests/test_published_retrieval.py) |
| C3 | Managed retries produce one retrieval outcome. Pure policy evaluation remains independent of the recorder. | [Logical retry](../tests/test_conversation_audit.py), [authorization](../tests/test_authorization.py) |
| D1 | Link replay and verification by publication ID. Rebuild uses a new ID with the prior ID retained. Preserve failed attempts. | [Publication audit](../tests/test_publication_audit.py), [controller](../tests/test_governed_ingestion.py) |
| D2 | Prevent activation when capacity is unavailable. Reconcile a lost acknowledgement against the actual revision. Keep selection reads free of writes. | [Selection and recovery](../tests/test_publication_audit.py) |

Run focused checks with `python -B -m pytest -q -p no:cacheprovider tests/test_audit.py tests/test_conversation_audit.py tests/test_publication_audit.py tests/test_config.py tests/test_synthetic_data_schema.py`. Use the [offline regression command](database-governance-acceptance.md#scope-of-the-evidence) separately. Neither run establishes database privileges, crash recovery or persistent audit guarantees.
