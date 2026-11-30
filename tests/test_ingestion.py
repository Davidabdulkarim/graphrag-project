"""Tests for complete dataset preflight and ingestion orchestration."""

from datetime import date, datetime
import logging
from unittest.mock import MagicMock

import pytest

from graphrag.ingestion import DatasetIngestionError, IngestionSummary, ingest_dataset
import graphrag.ingestion as ingestion_module
import graphrag.node_ingestion as node_module
import graphrag.relationship_ingestion as relationship_module
from graphrag.synthetic_data.config import EntityCounts, SyntheticDataConfig
from graphrag.synthetic_data.generator import SyntheticDataset, generate_initial_dataset
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS, ENTITY_MODELS, entity_identity
from graphrag.synthetic_data.schema import RELATIONSHIP_ENDPOINTS, ProjectStatus, Relationship


def dataset() -> SyntheticDataset:
    config = SyntheticDataConfig(
        schema_version="1.0",
        seed=92,
        reference_date=date(2026, 6, 1),
        counts=EntityCounts(
            employees=30, departments=5, projects=12, skills=20,
            technologies=12, clients=8, offices=4,
        ),
        ground_truth_dir="data/ground_truth",
        documents_dir="data/documents",
    )
    return generate_initial_dataset(config)


class TransactionMock:
    def __init__(self, *, created_ratio: float = 1.0, first_retry_created: int | None = None):
        self.created_ratio = created_ratio
        self.first_retry_created = first_retry_created
        self.attempt = 0
        self.run = MagicMock(side_effect=self._run)

    def _run(self, query, *, rows):
        result = MagicMock()
        if "relationship_count" in query:
            result.data.return_value = [
                {"source_count": 1, "target_count": 1, "relationship_count": 0}
                for _ in rows
            ]
        else:
            result.single.return_value = {"processed_count": len(rows)}
            created = int(len(rows) * self.created_ratio)
            if self.attempt == 0 and self.first_retry_created is not None:
                created = self.first_retry_created
            summary = result.consume.return_value
            summary.counters.nodes_created = created if "count(n)" in query else 0
            summary.counters.relationships_created = created if "count(r) AS processed_count" in query else 0
        return result


def make_session(
    *,
    created_ratio: float = 1.0,
    fail_relationship_type: str | None = None,
    fail_relationship_batch: int | None = None,
    failure_transaction: int | None = None,
    retry_first_batch: bool = False,
    retry_relationship_type: str | None = None,
):
    session = MagicMock()
    transaction = TransactionMock(
        created_ratio=created_ratio,
        first_retry_created=99 if retry_first_batch or retry_relationship_type is not None else None,
    )
    transaction_index = -1

    def execute_write(callback, *args):
        nonlocal transaction_index
        transaction_index += 1
        relationship_type = args[3] if callback is relationship_module._write_batch else None
        if failure_transaction == transaction_index:
            raise RuntimeError("simulated transaction failure")
        if (fail_relationship_type is not None and relationship_type == fail_relationship_type
                and (fail_relationship_batch is None or args[4] == fail_relationship_batch)):
            raise RuntimeError("simulated transient connection failure password=secret")
        if ((retry_relationship_type is not None and relationship_type == retry_relationship_type)
                or (retry_first_batch and transaction_index == 0 and callback is node_module._write_batch)):
            transaction.attempt = 0
            callback(transaction, *args)
        transaction.attempt = 1
        return callback(transaction, *args)

    session.execute_write.side_effect = execute_write
    return session, transaction


def test_orchestration_returns_processed_and_created_counts():
    source = dataset()
    first_session, _ = make_session(created_ratio=1.0)
    first = ingest_dataset(first_session, source, date(2026, 6, 1))
    assert first == IngestionSummary(
        nodes_processed=len(source.entities),
        nodes_created=len(source.entities),
        relationships_processed=len(source.relationships),
        relationships_created=len(source.relationships),
    )

    update_session, _ = make_session(created_ratio=0.0)
    updated = ingest_dataset(update_session, source, date(2026, 6, 1))
    assert updated.nodes_processed == len(source.entities)
    assert updated.nodes_created == 0
    assert updated.relationships_processed == len(source.relationships)
    assert updated.relationships_created == 0


@pytest.mark.parametrize("batch_size", [0, -1, True, 1.5, "2"])
def test_invalid_batch_size_fails_before_database_writes(batch_size):
    session, _ = make_session()
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, dataset(), date(2026, 6, 1), batch_size=batch_size)
    assert error.value.stage == "preflight"
    assert type(error.value) is DatasetIngestionError
    assert error.value.failure_category == "validation"
    assert error.value.commit_outcome == "not_started"
    assert type(error.value.__cause__) is ValueError
    assert str(error.value.__cause__) == "batch_size must be a positive integer"
    session.execute_write.assert_not_called()


def test_invalid_batch_size_stops_before_model_and_domain_validation(monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("preflight model or domain validation started")
    monkeypatch.setattr(ingestion_module, "validate_entities", unexpected)
    monkeypatch.setattr(ingestion_module, "validate_synthetic_dataset", unexpected)
    session, _ = make_session()
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, dataset(), date(2026, 6, 1), batch_size=0)
    assert error.value.stage == "preflight"
    session.execute_write.assert_not_called()


@pytest.mark.parametrize(
    "entity_type,field,bad_value",
    [("Employee", "hire_date", datetime(2020, 1, 1, 10)),
     ("Project", "budget", float("nan"))],
)
def test_manipulated_entity_raw_values_fail_before_domain_validation_or_writes(entity_type, field, bad_value):
    source = dataset()
    entity = next(entity for entity in source.entities if entity.entity_type == entity_type)
    source.entities[source.entities.index(entity)] = entity.model_copy(update={field: bad_value})
    session, _ = make_session()
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1))
    assert error.value.stage == "preflight"
    assert error.value.commit_outcome == "not_started"
    assert error.value.confirmed == IngestionSummary()
    session.execute_write.assert_not_called()


def test_late_relationship_model_failure_is_found_before_node_writes():
    source = dataset()
    edge = source.relationships[-1]
    source.relationships[-1] = edge.model_copy(update={"revision": True})
    session, _ = make_session()
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1))
    assert error.value.stage == "preflight"
    cause = error.value.__cause__
    assert type(cause) is ValueError
    assert type(cause.__cause__) is ValueError
    assert str(cause.__cause__) == "revision must be an integer"
    session.execute_write.assert_not_called()


def test_relationship_stage_error_reports_all_confirmed_node_and_relationship_batches(caplog):
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    source = dataset()
    fail_type = "WORKS_ON"
    session, _ = make_session(fail_relationship_type=fail_type)
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1), batch_size=1000)

    type_order = list(RELATIONSHIP_ENDPOINTS)
    expected_relationships = sum(
        edge.relationship_type in type_order[: type_order.index(fail_type)]
        for edge in source.relationships
    )
    assert error.value.stage == "relationships"
    assert error.value.record_type == fail_type
    assert error.value.batch_number == 1
    assert error.value.commit_outcome == "unknown"
    assert type(error.value) is DatasetIngestionError
    assert error.value.failure_category == "database"
    assert type(error.value.__cause__) is relationship_module.RelationshipBatchIngestionError
    assert type(error.value.__cause__.__cause__) is RuntimeError
    assert error.value.confirmed.nodes_processed == len(source.entities)
    assert error.value.confirmed.nodes_created == len(source.entities)
    assert error.value.confirmed.relationships_processed == expected_relationships
    assert error.value.confirmed.relationships_created == expected_relationships
    assert "secret" not in str(error.value)
    assert "secret" in str(error.value.__cause__.__cause__)
    assert "secret" not in caplog.text
    assert all("secret" not in str(record.__dict__) for record in caplog.records)
    assert sum(record.levelno == logging.ERROR for record in caplog.records) == 1
    assert sum("Ingestion batch committed" in record.message for record in caplog.records) == (
        len({entity.entity_type for entity in source.entities})
        + type_order.index(fail_type)
    )


def test_node_stage_error_reports_confirmed_batches_within_failed_stage(caplog):
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    source = dataset()
    session, _ = make_session(failure_transaction=1)
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1), batch_size=10)
    assert error.value.stage == "nodes"
    assert error.value.record_type == "Employee"
    assert error.value.batch_number == 2
    assert error.value.commit_outcome == "unknown"
    assert error.value.confirmed.nodes_processed == 10
    assert error.value.confirmed.nodes_created == 10
    assert error.value.confirmed.relationships_processed == 0
    assert error.value.failure_category == "database"
    assert type(error.value.__cause__) is node_module.NodeBatchIngestionError
    assert type(error.value.__cause__.__cause__) is RuntimeError
    failure, = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert (failure.stage, failure.record_type, failure.batch_number) == ("nodes", "Employee", 2)
    assert (failure.failure_category, failure.commit_outcome) == ("database", "unknown")
    assert (failure.confirmed_nodes_processed, failure.confirmed_nodes_created,
            failure.confirmed_relationships_processed, failure.confirmed_relationships_created) == (10, 10, 0, 0)
    assert session.execute_write.call_count == 2
    successes = [record for record in caplog.records if record.message == "Ingestion batch committed"]
    assert len(successes) == 1
    assert successes[0].record_type == "Employee"
    assert successes[0].batch_number == 1


def test_retry_callback_only_contributes_final_counts_and_success_log_once(caplog):
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    source = dataset()
    session, _ = make_session(retry_first_batch=True)
    summary = ingest_dataset(session, source, date(2026, 6, 1), batch_size=10_000)
    assert summary.nodes_processed == len(source.entities)
    assert summary.nodes_created == len(source.entities)
    assert summary.relationships_processed == len(source.relationships)
    assert summary.relationships_created == len(source.relationships)
    batch_logs = [record for record in caplog.records if record.message == "Ingestion batch committed"]
    assert len(batch_logs) == session.execute_write.call_count
    first_node_batch = next(record for record in batch_logs if record.stage == "nodes")
    assert first_node_batch.created_count == sum(
        entity.entity_type == first_node_batch.record_type for entity in source.entities
    )


def test_failed_relationship_batch_does_not_emit_success_progress_for_that_batch(caplog):
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    source = dataset()
    session, _ = make_session(fail_relationship_type="WORKS_IN")
    with pytest.raises(DatasetIngestionError):
        ingest_dataset(session, source, date(2026, 6, 1), batch_size=10_000)
    node_successes = [
        record for record in caplog.records
        if record.message == "Ingestion batch committed" and record.stage == "nodes"
    ]
    assert len(node_successes) == len({entity.entity_type for entity in source.entities})
    assert not [
        record for record in caplog.records
        if record.message == "Ingestion batch committed" and record.stage == "relationships"
    ]


def test_preflight_order_and_one_preparation_pass(monkeypatch):
    source = dataset()
    order = []
    for name, marker in (
        ("validate_entities", "models"),
        ("_validate_relationships", "relationships"),
        ("validate_synthetic_dataset", "domain"),
        ("_group_validated_entities", "nodes_serialized"),
        ("_group_validated_relationships", "relationships_serialized"),
    ):
        original = getattr(ingestion_module, name)
        def wrapper(*args, _original=original, _marker=marker, **kwargs):
            order.append(_marker)
            return _original(*args, **kwargs)
        monkeypatch.setattr(ingestion_module, name, wrapper)
    session, _ = make_session()
    original_write = session.execute_write.side_effect
    def write(*args):
        if "write" not in order:
            order.append("write")
        return original_write(*args)
    session.execute_write.side_effect = write
    ingest_dataset(session, source, date(2026, 6, 1))
    assert order == ["models", "relationships", "domain", "nodes_serialized",
                     "relationships_serialized", "write"]


def test_each_model_is_revalidated_and_serialized_once(monkeypatch):
    source = dataset()
    validated = {name: 0 for name in ENTITY_MODELS}
    serialized = {name: 0 for name in ENTITY_MODELS}
    relationship_validated = 0
    relationship_serialized = 0
    for name, model in ENTITY_MODELS.items():
        original = model.model_validate
        def count_validation(cls, value, *args, _name=name, _original=original, **kwargs):
            validated[_name] += 1
            return _original(value, *args, **kwargs)
        monkeypatch.setattr(model, "model_validate", classmethod(count_validation))
    original_relationship_validate = Relationship.model_validate
    def count_relationship_validation(cls, value, *args, **kwargs):
        nonlocal relationship_validated
        relationship_validated += 1
        return original_relationship_validate(value, *args, **kwargs)
    monkeypatch.setattr(Relationship, "model_validate", classmethod(count_relationship_validation))
    original_node_serialize = node_module._serialize_validated_entity
    def count_node_serialize(entity):
        serialized[entity.entity_type] += 1
        return original_node_serialize(entity)
    monkeypatch.setattr(node_module, "_serialize_validated_entity", count_node_serialize)
    original_relationship_serialize = relationship_module._serialize_relationship
    def count_relationship_serialize(relationship, trusted_type):
        nonlocal relationship_serialized
        relationship_serialized += 1
        return original_relationship_serialize(relationship, trusted_type)
    monkeypatch.setattr(relationship_module, "_serialize_relationship", count_relationship_serialize)
    session, _ = make_session()
    ingest_dataset(session, source, date(2026, 6, 1))
    for name in ENTITY_MODELS:
        expected = sum(entity.entity_type == name for entity in source.entities)
        assert validated[name] == expected
        assert serialized[name] == expected
    assert relationship_validated == len(source.relationships)
    assert relationship_serialized == len(source.relationships)


@pytest.mark.parametrize("failure", ["duplicate_id", "missing_endpoint", "duplicate_edge", "counts", "domain_date"])
def test_complete_preflight_failures_prevent_all_writes(failure):
    source = dataset()
    kwargs = {}
    if failure == "duplicate_id":
        first = source.entities[0]
        second = source.entities[1]
        field = next(name for name in type(second).model_fields if name.endswith("_id"))
        source.entities[1] = second.model_copy(update={field: getattr(first, next(
            name for name in type(first).model_fields if name.endswith("_id")
        ))})
    elif failure == "missing_endpoint":
        source.relationships[-1] = source.relationships[-1].model_copy(update={"target_id": "missing"})
    elif failure == "duplicate_edge":
        source.relationships.append(source.relationships[0])
    elif failure == "counts":
        kwargs["expected_counts"] = {"employees": 999}
    else:
        project = next(entity for entity in source.entities
                       if entity.entity_type == "Project" and entity.status == ProjectStatus.ACTIVE)
        source.entities[source.entities.index(project)] = project.model_copy(update={"status": ProjectStatus.PLANNED})
    session, _ = make_session()
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1), **kwargs)
    assert error.value.stage == "preflight"
    assert error.value.commit_outcome == "not_started"
    expected_cause = {
        "counts": "expected 999 employees",
        "domain_date": "planned project must start after the reference date",
    }.get(failure)
    assert error.value.failure_category == "validation"
    assert type(error.value.__cause__) is ValueError
    if expected_cause:
        assert expected_cause in str(error.value.__cause__)
        assert error.value.__cause__.__cause__ is None
    session.execute_write.assert_not_called()


def test_oversized_id_in_later_dataset_batch_fails_before_any_write():
    source = dataset()
    entity = source.entities[-1]
    label, previous_id = entity_identity(entity)
    id_field = ENTITY_ID_FIELDS[label]
    oversized = "private-identifier-" + "x" * 16384
    source.entities[-1] = entity.model_copy(update={id_field: oversized})
    for index, edge in enumerate(source.relationships):
        endpoints = {
            field: oversized for field in ("source_id", "target_id")
            if getattr(edge, field) == previous_id
        }
        if endpoints:
            source.relationships[index] = edge.model_copy(update=endpoints)
    session, transaction = make_session()

    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1), batch_size=1)

    assert error.value.stage == "preflight"
    assert error.value.failure_category == "validation"
    assert error.value.confirmed == IngestionSummary()
    assert error.value.commit_outcome == "not_started"
    assert "private-identifier" not in str(error.value)
    assert str(error.value.__cause__) == f"{label}.{id_field} exceeds the 7,680-byte UTF-8 limit"
    session.execute_write.assert_not_called()
    transaction.run.assert_not_called()


def test_late_relationship_serialization_failure_prevents_first_node_write(monkeypatch):
    source = dataset()
    def fail_serialization(*_args):
        raise ValueError("password=secret-property")
    monkeypatch.setattr(ingestion_module, "_group_validated_relationships", fail_serialization)
    session, _ = make_session()
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1))
    assert error.value.stage == "preflight"
    assert "secret-property" not in str(error.value)
    assert "secret-property" in str(error.value.__cause__)
    session.execute_write.assert_not_called()


def test_later_relationship_batch_reports_confirmed_same_type_progress(caplog):
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    source = dataset()
    session, _ = make_session(fail_relationship_type="WORKS_IN", fail_relationship_batch=2)
    with pytest.raises(DatasetIngestionError) as error:
        ingest_dataset(session, source, date(2026, 6, 1), batch_size=5)
    assert error.value.stage == "relationships"
    assert error.value.record_type == "WORKS_IN"
    assert error.value.batch_number == 2
    assert error.value.commit_outcome == "unknown"
    assert error.value.confirmed.relationships_processed == 5
    assert error.value.confirmed.relationships_created == 5
    assert sum(record.levelno == logging.ERROR for record in caplog.records) == 1
    assert not any(record.message == "Ingestion batch committed" and
                   record.stage == "relationships" and record.batch_number == 2
                   for record in caplog.records)


@pytest.mark.parametrize("retry_nodes,retry_relationships", [(False, False), (True, False), (False, True), (True, True)])
def test_retry_final_results_and_stage_completion_logs(caplog, retry_nodes, retry_relationships):
    caplog.set_level(logging.INFO, logger="graphrag.ingestion")
    source = dataset()
    session, transaction = make_session(
        retry_relationship_type="WORKS_IN" if retry_relationships else None,
        retry_first_batch=retry_nodes,
    )
    summary = ingest_dataset(session, source, date(2026, 6, 1), batch_size=10_000)
    assert summary.relationships_created == len(source.relationships)
    assert summary.nodes_created == len(source.entities)
    assert summary.nodes_processed == len(source.entities)
    assert summary.relationships_processed == len(source.relationships)
    queries = [call.args[0] for call in transaction.run.call_args_list]
    assert sum("count(n) AS processed_count" in query for query in queries) == (
        len({entity.entity_type for entity in source.entities}) + retry_nodes
    )
    assert sum("count(r) AS processed_count" in query for query in queries) == (
        len({edge.relationship_type for edge in source.relationships}) + retry_relationships
    )
    assert [record.message for record in caplog.records].count("Node ingestion completed") == 1
    assert [record.message for record in caplog.records].count("Relationship ingestion completed") == 1
    assert sum(record.message == "Ingestion batch committed" for record in caplog.records) == session.execute_write.call_count
