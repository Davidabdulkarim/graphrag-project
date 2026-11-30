"""Unit tests for safe, batched Neo4j relationship ingestion."""

from datetime import date, datetime
from inspect import Parameter, signature
from unittest.mock import MagicMock

import pytest
from neo4j.time import Date

from graphrag.relationship_ingestion import (
    MAX_NEO4J_INTEGER,
    MIN_NEO4J_INTEGER,
    RelationshipBatchIngestionError,
    RelationshipProcessingCountError,
    _preflight,
    _run_prepared_relationships,
    ingest_relationships,
)
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS, RELATIONSHIP_TYPES
from graphrag.synthetic_data.schema import (
    RELATIONSHIP_ENDPOINTS,
    Client,
    Department,
    Employee,
    Entity,
    Office,
    Project,
    ProjectPriority,
    ProjectStatus,
    Relationship,
    Skill,
    Technology,
)


def graph() -> tuple[list[Entity], list[Relationship]]:
    entities: list[Entity] = [
        Employee(employee_id="E1", first_name="A", last_name="B", email="a@b.test",
                 job_title="Analyst", hire_date=date(2020, 1, 1), employment_status="active"),
        Department(department_id="D1", name="Dept", description="Department"),
        Project(project_id="P1", name="Project", description="Project", status=ProjectStatus.ACTIVE,
                priority=ProjectPriority.HIGH, start_date=date(2025, 1, 1), end_date=date(2026, 1, 1),
                budget=10.0, currency="USD"),
        Skill(skill_id="S1", name="Skill", category="Engineering", description="Skill"),
        Technology(technology_id="T1", name="Tech", category="Engineering", description="Tech"),
        Client(client_id="C1", name="Client", industry="Tech", country="Sweden"),
        Office(office_id="O1", name="Office", city="Stockholm", country="Sweden"),
        Employee(employee_id="E2", first_name="C", last_name="D", email="c@d.test",
                 job_title="Manager", hire_date=date(2020, 1, 1), employment_status="active"),
        Project(project_id="P2", name="Project 2", description="Project", status=ProjectStatus.ACTIVE,
                priority=ProjectPriority.HIGH, start_date=date(2025, 1, 1), end_date=date(2026, 1, 1),
                budget=10.0, currency="USD"),
    ]
    relationships = [
        Relationship(relationship_type="WORKS_IN", source_type="Employee", source_id="E1", target_type="Department", target_id="D1"),
        Relationship(relationship_type="REPORTS_TO", source_type="Employee", source_id="E1", target_type="Employee", target_id="E2"),
        Relationship(relationship_type="WORKS_ON", source_type="Employee", source_id="E1", target_type="Project", target_id="P1",
                     properties={"role": "Engineer", "allocation_percentage": 50, "start_date": "2025-01-01", "end_date": "2025-12-31"}),
        Relationship(relationship_type="MANAGES", source_type="Employee", source_id="E1", target_type="Project", target_id="P1"),
        Relationship(relationship_type="LEADS", source_type="Employee", source_id="E1", target_type="Department", target_id="D1"),
        Relationship(relationship_type="HAS_SKILL", source_type="Employee", source_id="E1", target_type="Skill", target_id="S1",
                     properties={"proficiency": "advanced", "years_experience": 4.0}),
        Relationship(relationship_type="BASED_AT", source_type="Employee", source_id="E1", target_type="Office", target_id="O1"),
        Relationship(relationship_type="HAS_EXPERIENCE_WITH", source_type="Employee", source_id="E1", target_type="Technology", target_id="T1",
                     properties={"years_experience": 3.0}),
        Relationship(relationship_type="REQUIRES_SKILL", source_type="Project", source_id="P1", target_type="Skill", target_id="S1",
                     properties={"required_proficiency": "intermediate"}),
        Relationship(relationship_type="USES_TECHNOLOGY", source_type="Project", source_id="P1", target_type="Technology", target_id="T1"),
        Relationship(relationship_type="DEPENDS_ON", source_type="Project", source_id="P1", target_type="Project", target_id="P2"),
        Relationship(relationship_type="DELIVERED_FOR", source_type="Project", source_id="P1", target_type="Client", target_id="C1"),
        Relationship(relationship_type="OWNS", source_type="Department", source_id="D1", target_type="Project", target_id="P1"),
        Relationship(relationship_type="LOCATED_AT", source_type="Department", source_id="D1", target_type="Office", target_id="O1"),
        Relationship(relationship_type="RELATED_TO", source_type="Skill", source_id="S1", target_type="Technology", target_id="T1"),
    ]
    return entities, relationships


def session_mock(
    *,
    inspection_batches: list[list[dict[str, int]]] | None = None,
    processed_counts: list[int] | None = None,
    created_counts: list[int] | None = None,
    missing_result_batches: set[int] | None = None,
    failure_batch: int | None = None,
    failure: Exception | None = None,
):
    """Mock managed transactions with configurable per-batch inspection/write results."""
    session = MagicMock()
    tx = MagicMock()
    batch_index = -1

    def run(query, *, rows):
        if "relationship_count" in query:
            result = MagicMock()
            if inspection_batches is None:
                result.data.return_value = [
                    {"source_count": 1, "target_count": 1, "relationship_count": 0}
                    for _ in rows
                ]
            else:
                result.data.return_value = inspection_batches[batch_index]
            return result
        result = MagicMock()
        count = len(rows) if processed_counts is None else processed_counts[batch_index]
        result.single.return_value = (
            None if missing_result_batches and batch_index in missing_result_batches
            else {"processed_count": count}
        )
        result.consume.return_value.counters.relationships_created = (
            len(rows) if created_counts is None else created_counts[batch_index]
        )
        return result

    tx.run.side_effect = run

    def execute_write(callback, *args):
        nonlocal batch_index
        batch_index += 1
        if failure_batch == batch_index + 1:
            raise failure or RuntimeError("simulated database failure")
        return callback(tx, *args)

    session.execute_write.side_effect = execute_write
    return session, tx


@pytest.mark.parametrize("relationship", graph()[1], ids=lambda rel: rel.relationship_type)
def test_all_relationship_queries_use_exact_mapped_labels_ids_direction_and_parameters(relationship):
    entities, _ = graph()
    session, tx = session_mock()
    assert ingest_relationships(session, entities, [relationship]) == 1
    inspect, write = [call.args[0] for call in tx.run.call_args_list]
    source_label, target_label = RELATIONSHIP_ENDPOINTS[relationship.relationship_type]
    source_field = ENTITY_ID_FIELDS[source_label]
    target_field = ENTITY_ID_FIELDS[target_label]
    source_pattern = f"(s:{source_label} {{{source_field}: row.source_id}})"
    target_pattern = f"(t:{target_label} {{{target_field}: row.target_id}})"
    edge_pattern = f"-[r:{relationship.relationship_type}]->"
    assert source_pattern in inspect and target_pattern in inspect
    assert source_pattern in write and target_pattern in write
    assert edge_pattern in inspect and edge_pattern in write
    assert f"MATCH (s:{source_label} {{{source_field}: row.source_id}})" in write
    assert f"MATCH (t:{target_label} {{{target_field}: row.target_id}})" in write
    assert "UNWIND $rows AS row" in inspect and "UNWIND $rows AS row" in write
    assert "MERGE (s)-[r:" in write and "SET r = row.properties" in write
    for call in tx.run.call_args_list:
        row = call.kwargs["rows"][0]
        assert row["source_id"] == relationship.source_id
        assert row["target_id"] == relationship.target_id
        assert row["properties"]["revision"] == relationship.revision


def test_mapping_covers_all_relationship_types_and_entity_identifiers():
    assert {edge.relationship_type for edge in graph()[1]} == RELATIONSHIP_TYPES
    assert set(ENTITY_ID_FIELDS) == {"Employee", "Department", "Project", "Skill", "Technology", "Client", "Office"}


@pytest.mark.parametrize("relationship_type", ["WORKS_ON", "HAS_SKILL", "REQUIRES_SKILL", "HAS_EXPERIENCE_WITH"])
def test_typed_relationship_properties_are_serialized(relationship_type):
    entities, relationships = graph()
    edge = next(item for item in relationships if item.relationship_type == relationship_type)
    session, tx = session_mock()
    ingest_relationships(session, entities, [edge])
    props = tx.run.call_args.kwargs["rows"][0]["properties"]
    if relationship_type == "WORKS_ON":
        assert props["start_date"] == Date.from_native(date(2025, 1, 1))
        assert props["end_date"] == Date.from_native(date(2025, 12, 31))
        assert props["allocation_percentage"] == 50.0
    elif relationship_type == "HAS_SKILL":
        assert props["proficiency"] == "advanced" and props["years_experience"] == 4.0
    elif relationship_type == "REQUIRES_SKILL":
        assert props["required_proficiency"] == "intermediate"
    else:
        assert props["years_experience"] == 3.0


@pytest.mark.parametrize("mutation", [
    {"relationship_type": "X) DETACH DELETE n //"}, {"source_id": ["invalid"]},
    {"target_id": ""}, {"source_type": "Office"},
    {"properties": {"proficiency": "expert", "years_experience": float("nan")}},
    {"revision": -1}, {"revision": MAX_NEO4J_INTEGER + 1}, {"revision": True}, {"revision": 3.5},
    {"properties": {"proficiency": "expert", "years_experience": 1 << 63}},
], ids=["query-text-type", "unhashable-source-id", "empty-target-id", "wrong-endpoint-type",
        "nonfinite-property", "negative-revision", "revision-overflow", "boolean-revision",
        "float-revision", "property-overflow"])
def test_manipulated_relationships_fail_preflight_without_writes(mutation):
    entities, relationships = graph()
    bad = relationships[5].model_copy(update=mutation)
    session, _ = session_mock()
    with pytest.raises(ValueError, match="preflight|reference validation"):
        ingest_relationships(session, entities, [relationships[0], bad])
    session.execute_write.assert_not_called()


@pytest.mark.parametrize(("endpoint", "entity_index"), [("source_id", 0), ("target_id", 1)])
@pytest.mark.parametrize("matching_entity", [False, True])
def test_oversized_relationship_endpoint_fails_before_any_write(endpoint, entity_index, matching_entity):
    entities, edges = graph()
    edge = edges[0]
    oversized = "\U0001f600" * 1920 + "x"
    edge = edge.model_copy(update={endpoint: oversized})
    if matching_entity:
        entity = entities[entity_index]
        id_field = ENTITY_ID_FIELDS[entity.entity_type]
        entities[entity_index] = entity.model_copy(update={id_field: oversized})
        rejected_field = f"{entity.entity_type}.{id_field}"
    else:
        rejected_field = f"{edge.relationship_type}.{endpoint}"
    session, transaction = session_mock()

    with pytest.raises(ValueError, match="^Relationship graph reference validation failed$") as error:
        ingest_relationships(session, entities, [edge])

    assert str(error.value.__cause__) == f"{rejected_field} exceeds the 7,680-byte UTF-8 limit"
    session.execute_write.assert_not_called()
    transaction.run.assert_not_called()


@pytest.mark.parametrize("endpoint", ["source_id", "target_id"])
def test_invalid_unicode_relationship_endpoint_fails_before_any_write(endpoint):
    entities, edges = graph()
    edge = edges[0].model_copy(update={endpoint: "private-identifier\ud800"})
    session, transaction = session_mock()

    with pytest.raises(ValueError, match="^Relationship preflight failed for WORKS_IN relationship at position 1$"):
        ingest_relationships(session, entities, [edge])

    session.execute_write.assert_not_called()
    transaction.run.assert_not_called()


def test_relationship_preserves_exact_unicode_endpoint_ids_at_limit():
    entities, edges = graph()
    source_id = "\U0001f600" * 1919 + "e\u0301x"
    target_id = "\u00e9" * 3840
    entities[0] = entities[0].model_copy(update={"employee_id": source_id})
    entities[1] = entities[1].model_copy(update={"department_id": target_id})
    edge = edges[0].model_copy(update={"source_id": source_id, "target_id": target_id})
    session, transaction = session_mock()

    assert ingest_relationships(session, entities, [edge]) == 1
    for call in transaction.run.call_args_list:
        row, = call.kwargs["rows"]
        assert (row["source_id"], row["target_id"]) == (source_id, target_id)


def test_invalid_manipulated_entity_identifier_fails_preflight():
    entities, relationships = graph()
    entities[0] = entities[0].model_copy(update={"employee_id": []})
    session, _ = session_mock()
    with pytest.raises(ValueError, match="preflight"):
        ingest_relationships(session, entities, relationships)
    session.execute_write.assert_not_called()


@pytest.mark.parametrize("value", [datetime(2025, 1, 1, 12), float("inf"), float("nan"), MIN_NEO4J_INTEGER - 1])
def test_unsupported_raw_relationship_values_fail_before_writes(value):
    entities, relationships = graph()
    edge = next(item for item in relationships if item.relationship_type == "HAS_SKILL")
    bad = edge.model_copy(update={"properties": {"proficiency": "advanced", "years_experience": value}})
    session, _ = session_mock()
    with pytest.raises(ValueError):
        ingest_relationships(session, entities, [bad])
    session.execute_write.assert_not_called()


@pytest.mark.parametrize("inspection, kind", [
    ([{"source_count": 0, "target_count": 1, "relationship_count": 0}], "endpoint validation"),
    ([{"source_count": 1, "target_count": 1, "relationship_count": 2}], "duplicate relationship"),
    ([], "processing count"),
])
def test_inspection_missing_endpoint_duplicate_and_count_mismatch_fail_before_write(inspection, kind):
    entities, relationships = graph()
    session, tx = session_mock(inspection_batches=[inspection])
    with pytest.raises(RelationshipBatchIngestionError) as error:
        ingest_relationships(session, entities, [relationships[0]])
    assert error.value.failure_kind == kind
    assert tx.run.call_count == 1


def test_missing_target_database_node_has_endpoint_failure_kind_and_no_write():
    entities, relationships = graph()
    session, tx = session_mock(inspection_batches=[[
        {"source_count": 1, "target_count": 0, "relationship_count": 0},
    ]])
    with pytest.raises(RelationshipBatchIngestionError) as error:
        ingest_relationships(session, entities, [relationships[0]])
    assert error.value.failure_kind == "endpoint validation"
    assert tx.run.call_count == 1
    assert "SET r = row.properties" not in " ".join(call.args[0] for call in tx.run.call_args_list)


@pytest.mark.parametrize("endpoint_counts", [(2, 1), (1, 3)], ids=["multiple-sources", "multiple-targets"])
def test_ambiguous_database_endpoints_fail_before_writing(endpoint_counts):
    entities, relationships = graph()
    session, tx = session_mock(inspection_batches=[[
        {"source_count": endpoint_counts[0], "target_count": endpoint_counts[1], "relationship_count": 0},
    ]])
    with pytest.raises(RelationshipBatchIngestionError) as error:
        ingest_relationships(session, entities, [relationships[0]])
    assert error.value.failure_kind == "endpoint validation"
    assert tx.run.call_count == 1


def test_nondefault_revision_is_included_in_submitted_properties():
    entities, relationships = graph()
    edge = relationships[2].model_copy(update={"revision": 3})
    session, tx = session_mock()
    assert ingest_relationships(session, entities, [edge]) == 1
    write_call = tx.run.call_args_list[1]
    assert write_call.kwargs["rows"][0]["properties"]["revision"] == 3


def _five_same_type_edges():
    entities, relationships = graph()
    employees = [Employee(employee_id=f"E{i}", first_name="A", last_name="B", email=f"e{i}@b.test",
                          job_title="Analyst", hire_date=date(2020, 1, 1), employment_status="active")
                 for i in range(3, 5)]
    entities.extend(employees)
    edges = [relationships[0]] + [
        Relationship(relationship_type="WORKS_IN", source_type="Employee", source_id=employee.employee_id,
                     target_type="Department", target_id="D1")
        for employee in employees
    ]
    # Two additional unique source employees use existing distinct identities by adding them.
    for index in (5, 6):
        employee = Employee(employee_id=f"E{index}", first_name="A", last_name="B", email=f"e{index}@b.test",
                            job_title="Analyst", hire_date=date(2020, 1, 1), employment_status="active")
        entities.append(employee)
        edges.append(Relationship(relationship_type="WORKS_IN", source_type="Employee", source_id=employee.employee_id,
                                 target_type="Department", target_id="D1"))
    return entities, edges


def test_five_distinct_relationships_are_batched_2_2_1_and_counted():
    entities, edges = _five_same_type_edges()
    session, tx = session_mock()
    assert ingest_relationships(session, entities, edges, batch_size=2) == 5
    assert session.execute_write.call_count == 3
    assert [len(call.args[3]) for call in session.execute_write.call_args_list] == [2, 2, 1]
    assert [len(call.kwargs["rows"]) for call in tx.run.call_args_list if "relationship_count" in call.args[0]] == [2, 2, 1]


def test_later_batch_failure_has_context_and_stops_following_batches():
    entities, edges = _five_same_type_edges()
    failure = RuntimeError("database password=secret-value")
    session, tx = session_mock(failure_batch=2, failure=failure)
    with pytest.raises(RelationshipBatchIngestionError) as error:
        ingest_relationships(session, entities, edges, batch_size=2)
    assert error.value.batch_number == 2
    assert error.value.relationship_type == "WORKS_IN"
    assert session.execute_write.call_count == 2
    assert tx.run.call_count == 2  # inspection and write for successful batch one only
    assert error.value.__cause__ is failure
    assert "secret-value" not in str(error.value)


def test_mixed_types_are_grouped_deterministically_with_correct_rows():
    entities, relationships = graph()
    selected = [relationships[14], relationships[0], relationships[5], relationships[8]]
    session, _ = session_mock()
    assert ingest_relationships(session, entities, selected) == len(selected)
    calls = session.execute_write.call_args_list
    types = [call.args[4] for call in calls]
    assert types == ["WORKS_IN", "HAS_SKILL", "REQUIRES_SKILL", "RELATED_TO"]
    rows_by_type = {call.args[4]: call.args[3] for call in calls}
    assert rows_by_type["WORKS_IN"][0]["source_id"] == "E1"
    assert rows_by_type["HAS_SKILL"][0]["target_id"] == "S1"
    assert rows_by_type["REQUIRES_SKILL"][0]["source_id"] == "P1"
    assert rows_by_type["RELATED_TO"][0]["target_id"] == "T1"


def test_preflight_and_database_errors_are_sanitized_but_chained():
    entities, relationships = graph()
    sensitive = "password=very-secret"
    bad = relationships[5].model_copy(update={"properties": {"proficiency": sensitive}})
    session, _ = session_mock()
    with pytest.raises(ValueError) as validation_error:
        ingest_relationships(session, entities, [bad])
    assert sensitive not in str(validation_error.value)
    assert validation_error.value.__cause__ is not None

    database_error = RuntimeError(f"driver error {sensitive}")
    session, _ = session_mock(failure_batch=1, failure=database_error)
    with pytest.raises(RelationshipBatchIngestionError) as db_error:
        ingest_relationships(session, entities, [relationships[0]])
    assert sensitive not in str(db_error.value)
    assert db_error.value.__cause__ is database_error


def test_managed_transaction_retry_does_not_inflate_returned_count():
    entities, relationships = graph()
    session, tx = session_mock()
    callback_invocations = 0

    def execute_with_retry(callback, *args):
        nonlocal callback_invocations
        callback_invocations += 1
        callback(tx, *args)
        callback_invocations += 1
        return callback(tx, *args)

    session.execute_write.side_effect = execute_with_retry
    assert ingest_relationships(session, entities, [relationships[0]]) == 1
    assert callback_invocations == 2
    assert tx.run.call_count == 4  # both simulated attempts inspect and write


def test_duplicate_input_and_missing_local_endpoint_are_preflight_errors():
    entities, relationships = graph()
    session, _ = session_mock()
    with pytest.raises(ValueError, match="reference validation"):
        ingest_relationships(session, entities, [relationships[0], relationships[0]])
    session.execute_write.assert_not_called()
    missing = relationships[0].model_copy(update={"target_id": "missing"})
    with pytest.raises(ValueError, match="reference validation"):
        ingest_relationships(session, entities, [missing])
    session.execute_write.assert_not_called()


def test_empty_and_invalid_batch_size_behavior():
    session, _ = session_mock()
    assert ingest_relationships(session, [], []) == 0
    for size in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="batch_size"):
            ingest_relationships(session, [], [], batch_size=size)
    session.execute_write.assert_not_called()


@pytest.mark.parametrize("processed,missing", [(0, False), (2, False), (0, True)])
def test_processed_count_mismatches_include_missing_result_rows(processed, missing):
    entities, relationships = graph()
    session, tx = session_mock(
        processed_counts=[processed], missing_result_batches={0} if missing else None,
    )
    with pytest.raises(RelationshipBatchIngestionError) as error:
        ingest_relationships(session, entities, [relationships[0]])
    assert error.value.failure_kind == "processing count"
    assert error.value.batch_number == 1
    assert type(error.value) is RelationshipBatchIngestionError
    cause = error.value.__cause__
    assert type(cause) is RelationshipProcessingCountError
    assert (cause.relationship_type, cause.batch_number) == ("WORKS_IN", 1)
    assert cause.__cause__ is None
    assert tx.run.call_count == 2


def test_created_counters_across_mixed_existing_and_new_batches():
    entities, edges = _five_same_type_edges()
    session, _ = session_mock(created_counts=[2, 0, 1])
    processed, created = _run_prepared_relationships(
        session, _preflight(entities, edges), batch_size=2,
    )
    assert (processed, created) == (5, 3)


def test_public_signature_integer_return_and_batch_exception_contract():
    assert [(p.name, p.kind, p.default) for p in signature(ingest_relationships).parameters.values()] == [
        ("session", Parameter.POSITIONAL_OR_KEYWORD, Parameter.empty),
        ("entities", Parameter.POSITIONAL_OR_KEYWORD, Parameter.empty),
        ("relationships", Parameter.POSITIONAL_OR_KEYWORD, Parameter.empty),
        ("batch_size", Parameter.KEYWORD_ONLY, 500),
    ]
    entities, relationships = graph()
    session, _ = session_mock()
    assert type(ingest_relationships(session, entities, [relationships[0]])) is int
    failed, _ = session_mock(failure_batch=1, failure=RuntimeError("failure"))
    with pytest.raises(RelationshipBatchIngestionError) as error:
        ingest_relationships(failed, entities, [relationships[0]])
    assert str(error.value) == "Relationship ingestion database failure for WORKS_IN batch 1"


def test_missing_relationship_attribute_is_a_sanitized_preflight_error():
    entities, edges = graph()
    edge = edges[0].model_copy()
    del edge.target_id
    session, _ = session_mock()
    with pytest.raises(ValueError, match="^Relationship preflight failed for WORKS_IN relationship at position 1$") as error:
        ingest_relationships(session, entities, [edge])
    assert type(error.value) is ValueError
    assert type(error.value.__cause__) is AttributeError
    session.execute_write.assert_not_called()
