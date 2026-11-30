"""Unit tests for safe, batched Neo4j entity node ingestion."""

from datetime import date, datetime
from inspect import Parameter, signature
from unittest.mock import MagicMock

import pytest
from neo4j.time import Date

from graphrag.node_ingestion import (
    MAX_NEO4J_INTEGER,
    MIN_NEO4J_INTEGER,
    NodeBatchIngestionError,
    NodeProcessingCountError,
    _group_validated_entities,
    _run_prepared_nodes,
    _validate_entities,
    _serialize_property,
    ingest_nodes,
)
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS
from graphrag.synthetic_data.schema import (
    Client,
    Department,
    Employee,
    Entity,
    Office,
    Project,
    ProjectPriority,
    ProjectStatus,
    Skill,
    Technology,
)


def entities() -> list[Entity]:
    return [
        Employee(
            employee_id="E-1", first_name="A", last_name="B", email="a@b.invalid",
            job_title="Analyst", hire_date=date(2020, 1, 1), employment_status="active",
        ),
        Department(department_id="D-1", name="Delivery", description="A department"),
        Project(
            project_id="P-1", name="Project", description="A project", status=ProjectStatus.ACTIVE,
            priority=ProjectPriority.HIGH, start_date=date(2025, 1, 1), end_date=date(2026, 1, 1),
            budget=100.0, currency="USD",
        ),
        Skill(skill_id="S-1", name="Python", category="Engineering", description="Language"),
        Technology(technology_id="T-1", name="Neo4j", category="Database", description="Graph database"),
        Client(client_id="C-1", name="Client", industry="Technology", country="Sweden"),
        Office(office_id="O-1", name="Stockholm", city="Stockholm", country="Sweden"),
    ]


def make_transaction(*, processed_counts=None, created_counts=None, missing_result_at=None):
    transaction = MagicMock()

    def run(query, *, rows):
        index = transaction.run.call_count - 1
        result = MagicMock()
        result.single.return_value = (
            None if index == missing_result_at else
            {"processed_count": len(rows) if processed_counts is None else processed_counts[index]}
        )
        result.consume.return_value.counters.nodes_created = (
            0 if created_counts is None else created_counts[index]
        )
        return result

    transaction.run.side_effect = run
    return transaction


def make_session(*, execute_write=None, processed_counts=None, created_counts=None, missing_result_at=None):
    session = MagicMock()
    transaction = make_transaction(
        processed_counts=processed_counts, created_counts=created_counts,
        missing_result_at=missing_result_at,
    )
    if execute_write is None:
        session.execute_write.side_effect = lambda callback, *args: callback(transaction, *args)
    else:
        session.execute_write.side_effect = execute_write
    return session, transaction


@pytest.mark.parametrize("entity", entities(), ids=lambda entity: entity.entity_type)
def test_ingests_each_entity_type_with_mapped_parameterized_query(entity):
    session, transaction = make_session()

    assert ingest_nodes(session, [entity]) == 1

    label = entity.entity_type
    id_field = ENTITY_ID_FIELDS[label]
    call = transaction.run.call_args
    query = call.args[0]
    parameters = call.kwargs
    assert f"MERGE (n:{label} {{{id_field}: row.id}})" in query
    assert "UNWIND $rows AS row" in query
    assert "SET n = row.properties" in query
    assert getattr(entity, id_field) not in query
    assert parameters["rows"][0]["id"] == getattr(entity, id_field)
    assert parameters["rows"][0]["properties"][id_field] == getattr(entity, id_field)
    assert transaction.run.call_count == 1


def test_serializes_dates_enums_and_null_optional_properties():
    employee = entities()[0]
    session, transaction = make_session()

    ingest_nodes(session, [employee])

    properties = transaction.run.call_args.kwargs["rows"][0]["properties"]
    assert properties["hire_date"] == Date.from_native(date(2020, 1, 1))
    assert properties["employment_status"] == "active"
    assert "termination_date" not in properties


@pytest.mark.parametrize("value", [MIN_NEO4J_INTEGER, MAX_NEO4J_INTEGER])
def test_signed_64_bit_integer_boundaries_are_supported(value):
    assert _serialize_property(value, entity_type="Test", field="value") == value


@pytest.mark.parametrize("value", [MIN_NEO4J_INTEGER - 1, MAX_NEO4J_INTEGER + 1])
def test_integer_outside_signed_64_bit_range_fails_preflight(value):
    with pytest.raises(ValueError, match="signed 64-bit range"):
        _serialize_property(value, entity_type="Test", field="value")


def test_batch_size_one_executes_one_transaction_per_entity():
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(3)]
    session, _ = make_session()

    assert ingest_nodes(session, source, batch_size=1) == 3

    assert session.execute_write.call_count == 3


def test_exact_batch_boundary_uses_two_transactions():
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(4)]
    session, _ = make_session()

    assert ingest_nodes(session, source, batch_size=2) == 4

    assert session.execute_write.call_count == 2
    assert [len(call.args[2]) for call in session.execute_write.call_args_list] == [2, 2]


def test_incomplete_final_batch_is_bounded():
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(5)]
    session, _ = make_session()

    assert ingest_nodes(session, source, batch_size=2) == 5

    assert [len(call.args[2]) for call in session.execute_write.call_args_list] == [2, 2, 1]


def test_default_batch_size_is_500():
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(501)]
    session, _ = make_session()

    assert ingest_nodes(session, source) == 501

    assert [len(call.args[2]) for call in session.execute_write.call_args_list] == [500, 1]


def test_oversized_id_in_later_node_batch_fails_before_any_write():
    department = Department(department_id="first-batch", name="D", description="Desc")
    oversized = department.model_copy(update={"department_id": "\U0001f600" * 1920 + "x"})
    session, transaction = make_session()

    with pytest.raises(ValueError, match="^Node entity identity validation failed$") as error:
        ingest_nodes(session, [department, oversized], batch_size=1)

    assert str(error.value.__cause__) == "Department.department_id exceeds the 7,680-byte UTF-8 limit"
    session.execute_write.assert_not_called()
    transaction.run.assert_not_called()


def test_invalid_unicode_node_id_fails_before_any_write():
    department = Department(department_id="D", name="D", description="Desc")
    invalid = department.model_copy(update={"department_id": "private-identifier\ud800"})
    session, transaction = make_session()

    with pytest.raises(ValueError, match="^Node preflight failed for Department entity at position 2$"):
        ingest_nodes(session, [department, invalid], batch_size=1)

    session.execute_write.assert_not_called()
    transaction.run.assert_not_called()


def test_empty_input_does_not_open_a_transaction():
    session, _ = make_session()

    assert ingest_nodes(session, []) == 0

    session.execute_write.assert_not_called()


@pytest.mark.parametrize("batch_size", [0, -1, 1.5, True])
def test_invalid_batch_size_fails_before_write(batch_size):
    session, _ = make_session()

    with pytest.raises(ValueError, match="batch_size must be a positive integer"):
        ingest_nodes(session, entities(), batch_size=batch_size)

    session.execute_write.assert_not_called()


@pytest.mark.parametrize(
    "bad_entity",
    [
        Department(department_id="D-2", name="D", description="D").model_copy(
            update={"name": ["password=secret-value"]},
        ),
        Project(
            project_id="P-2", name="P", description="P", status=ProjectStatus.ACTIVE,
            priority=ProjectPriority.HIGH, start_date=date(2025, 1, 1),
            end_date=date(2026, 1, 1), budget=100.0, currency="USD",
        ).model_copy(update={"budget": 1 << 63}),
    ],
    ids=["unsupported-type", "integer-overflow"],
)
def test_invalid_late_property_fails_preflight_before_any_write(bad_entity):
    session, _ = make_session()

    with pytest.raises(ValueError, match="Node preflight failed") as error:
        ingest_nodes(session, [entities()[1], bad_entity])

    assert error.value.__cause__ is not None
    assert "secret-value" not in str(error.value)
    session.execute_write.assert_not_called()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_float_fails_preflight(value):
    invalid_project = entities()[2].model_copy(update={"budget": value})
    session, _ = make_session()

    with pytest.raises(ValueError, match="Node preflight failed"):
        ingest_nodes(session, [entities()[1], invalid_project])

    session.execute_write.assert_not_called()


def test_unexpected_datetime_fails_preflight_without_losing_time_component():
    invalid_employee = entities()[0].model_copy(
        update={"hire_date": datetime(2020, 1, 1, 12, 30)},
    )
    session, _ = make_session()

    with pytest.raises(ValueError, match="Node preflight failed for Employee"):
        ingest_nodes(session, [entities()[1], invalid_employee])

    session.execute_write.assert_not_called()


def test_manipulated_entity_type_is_not_echoed_in_preflight_error():
    invalid_employee = entities()[0].model_copy(
        update={"entity_type": "Employee password=secret-value"},
    )
    session, _ = make_session()

    with pytest.raises(ValueError) as error:
        ingest_nodes(session, [entities()[1], invalid_employee])

    assert "secret-value" not in str(error.value)
    assert "Employee password" not in str(error.value)
    session.execute_write.assert_not_called()


@pytest.mark.parametrize(
    "invalid_entity",
    [
        entities()[0].model_copy(update={"employee_id": ""}),
        entities()[1].model_copy(update={"name": ""}),
    ],
    ids=["invalid-identifier", "invalid-model-field"],
)
def test_invalid_identifier_or_model_field_fails_before_writes(invalid_entity):
    session, _ = make_session()

    with pytest.raises(ValueError, match="Node preflight failed"):
        ingest_nodes(session, [entities()[5], invalid_entity])

    session.execute_write.assert_not_called()


def test_duplicate_raw_ids_fail_preflight_before_any_write():
    employee, department = entities()[0], entities()[1]
    department = department.model_copy(update={"department_id": employee.employee_id})
    session, _ = make_session()

    with pytest.raises(ValueError, match="Node entity identity validation failed") as error:
        ingest_nodes(session, [employee, department])

    assert "E-1" not in str(error.value)
    session.execute_write.assert_not_called()


def test_transaction_retry_does_not_inflate_returned_count():
    entity = entities()[1]
    transaction = make_transaction()
    callbacks = 0

    def retrying_execute_write(callback, *args):
        nonlocal callbacks
        callbacks += 1
        callback(transaction, *args)
        callbacks += 1
        return callback(transaction, *args)

    session, _ = make_session(execute_write=retrying_execute_write)

    assert ingest_nodes(session, [entity]) == 1
    assert callbacks == 2
    assert transaction.run.call_count == 2


def test_mixed_entities_are_grouped_in_mapping_order_with_correct_identities():
    office = entities()[6]
    employee = entities()[0]
    source = [
        office,
        employee,
        entities()[1],
        office.model_copy(update={"office_id": "O-2"}),
        employee.model_copy(update={"employee_id": "E-2", "email": "e2@b.invalid"}),
    ]
    session, _ = make_session()

    assert ingest_nodes(session, source, batch_size=10) == len(source)

    queries = [call.args[1] for call in session.execute_write.call_args_list]
    rows_by_type = [call.args[2] for call in session.execute_write.call_args_list]
    assert [label for label in ENTITY_ID_FIELDS if any(f"n:{label} " in query for query in queries)] == [
        "Employee", "Department", "Office",
    ]
    assert [row["id"] for row in rows_by_type[0]] == ["E-1", "E-2"]
    assert [row["id"] for row in rows_by_type[1]] == ["D-1"]
    assert [row["id"] for row in rows_by_type[2]] == ["O-1", "O-2"]


def test_later_batch_failure_stops_and_full_replay_is_consistent():
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(5)]
    transaction = make_transaction()
    failure = RuntimeError("database unavailable")
    failed_session, _ = make_session(
        execute_write=lambda callback, *args: (
            callback(transaction, *args)
            if failed_session.execute_write.call_count == 1
            else (_ for _ in ()).throw(failure)
        ),
    )

    with pytest.raises(NodeBatchIngestionError) as error:
        ingest_nodes(failed_session, source, batch_size=2)

    assert error.value.entity_type == "Department"
    assert error.value.batch_number == 2
    assert error.value.__cause__ is failure
    assert failed_session.execute_write.call_count == 2
    first_attempt = failed_session.execute_write.call_args_list
    assert len(first_attempt[0].args[2]) == 2
    assert len(first_attempt[1].args[2]) == 2

    replay_session, _ = make_session()
    assert ingest_nodes(replay_session, source, batch_size=2) == 5
    replay_calls = replay_session.execute_write.call_args_list
    assert len(replay_calls) == 3
    for failed_call, replay_call in zip(first_attempt, replay_calls[:2]):
        assert failed_call.args[1:] == replay_call.args[1:]


def test_batch_failure_has_safe_context_and_preserves_cause():
    sensitive_error = RuntimeError("database failed password=secret-value")
    session, _ = make_session(execute_write=lambda *_: (_ for _ in ()).throw(sensitive_error))

    with pytest.raises(NodeBatchIngestionError) as error:
        ingest_nodes(session, [entities()[1]])

    assert error.value.entity_type == "Department"
    assert error.value.batch_number == 1
    assert str(error.value) == "Node ingestion failed for Department batch 1"
    assert error.value.__cause__ is sensitive_error


@pytest.mark.parametrize("processed,missing", [(0, False), (2, False), (0, True)])
def test_processing_count_mismatch_stops_later_batches(processed, missing):
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(3)]
    session, _ = make_session(
        processed_counts=[1, processed], missing_result_at=1 if missing else None,
    )
    with pytest.raises(NodeBatchIngestionError) as error:
        ingest_nodes(session, source, batch_size=1)
    assert error.value.batch_number == 2
    assert error.value.failure_kind == "processing count"
    assert type(error.value) is NodeBatchIngestionError
    assert type(error.value.__cause__) is NodeProcessingCountError
    assert error.value.__cause__.__cause__ is None
    assert session.execute_write.call_count == 2


def test_created_counters_use_final_retry_result_and_sum_batches():
    source = [Department(department_id=f"D-{i}", name="D", description="D") for i in range(2)]
    transaction = make_transaction(created_counts=[99, 1, 0])
    session = MagicMock()
    invocations = 0

    def execute_write(callback, *args):
        nonlocal invocations
        invocations += 1
        if invocations == 1:
            callback(transaction, *args)
        return callback(transaction, *args)

    session.execute_write.side_effect = execute_write
    processed, created = _run_prepared_nodes(
        session, _group_validated_entities(_validate_entities(source)), batch_size=1,
    )
    assert (processed, created) == (2, 1)
    assert transaction.run.call_count == 3


@pytest.mark.parametrize("bad_id", [["secret"], 123])
def test_malformed_identifiers_are_sanitized_preflight_errors(bad_id):
    bad = entities()[1].model_copy(update={"department_id": bad_id})
    session, _ = make_session()
    with pytest.raises(ValueError) as error:
        ingest_nodes(session, [bad])
    assert "secret" not in str(error.value)
    session.execute_write.assert_not_called()


def test_public_signature_integer_return_and_batch_exception_contract():
    assert [(p.name, p.kind, p.default) for p in signature(ingest_nodes).parameters.values()] == [
        ("session", Parameter.POSITIONAL_OR_KEYWORD, Parameter.empty),
        ("entities", Parameter.POSITIONAL_OR_KEYWORD, Parameter.empty),
        ("batch_size", Parameter.KEYWORD_ONLY, 500),
    ]
    session, _ = make_session()
    assert type(ingest_nodes(session, [entities()[1]])) is int
    failed, _ = make_session(execute_write=lambda *_: (_ for _ in ()).throw(RuntimeError("failure")))
    with pytest.raises(NodeBatchIngestionError) as error:
        ingest_nodes(failed, [entities()[1]])
    assert str(error.value) == "Node ingestion failed for Department batch 1"


def test_missing_model_attribute_is_a_sanitized_preflight_error():
    department = entities()[1].model_copy()
    del department.department_id
    session, _ = make_session()
    with pytest.raises(ValueError, match="^Node preflight failed for Department entity at position 1$") as error:
        ingest_nodes(session, [department])
    assert type(error.value) is ValueError
    assert type(error.value.__cause__) is AttributeError
    session.execute_write.assert_not_called()
