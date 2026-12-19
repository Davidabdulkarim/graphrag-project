"""Tests for Neo4j entity identity constraints."""

from unittest.mock import MagicMock

import pytest

from graphrag.constraints import constraint_name, initialize_constraints, verify_identity_constraints
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS


def records() -> list[dict[str, object]]:
    return [
        {
            "name": constraint_name(label, property_name),
            "type": "UNIQUENESS",
            "labelsOrTypes": [label],
            "properties": [property_name],
        }
        for label, property_name in ENTITY_ID_FIELDS.items()
    ]


def test_initializes_all_constraints_with_deterministic_queries_and_consumes_results():
    session = MagicMock()
    show_result = MagicMock()
    show_result.data.return_value = records()
    create_result = MagicMock()
    session.run.side_effect = [*([create_result] * 7), show_result]

    initialize_constraints(session)

    create_queries = [call.args[0] for call in session.run.call_args_list[:-1]]
    assert len(create_queries) == 7
    for (label, property_name), query in zip(ENTITY_ID_FIELDS.items(), create_queries):
        assert query == (
            f"CREATE CONSTRAINT {constraint_name(label, property_name)} IF NOT EXISTS "
            f"FOR (n:{label}) REQUIRE n.{property_name} IS UNIQUE"
        )
    assert session.run.call_args_list[-1].args == ("SHOW CONSTRAINTS",)
    assert create_result.consume.call_count == 7


def test_repeated_initialization_generates_the_same_idempotent_queries():
    session = MagicMock()
    show_result = MagicMock()
    show_result.data.return_value = records()
    session.run.side_effect = lambda query: show_result if query == "SHOW CONSTRAINTS" else MagicMock()

    initialize_constraints(session)
    first_run_queries = [call.args[0] for call in session.run.call_args_list]
    session.run.reset_mock()
    initialize_constraints(session)
    second_run_queries = [call.args[0] for call in session.run.call_args_list]

    assert second_run_queries == first_run_queries
    assert all("IF NOT EXISTS" in query for query in second_run_queries[:-1])


def test_missing_constraint_fails_verification():
    session = MagicMock()
    session.run.return_value.data.return_value = records()[:-1]

    with pytest.raises(RuntimeError, match="verification failed: missing"):
        initialize_constraints(session)


def test_mismatched_constraint_fails_verification():
    actual = records()
    actual[0]["properties"] = ["wrong_id"]
    session = MagicMock()
    session.run.return_value.data.return_value = actual

    with pytest.raises(RuntimeError, match="unexpected definition"):
        initialize_constraints(session)


def test_verification_is_read_only():
    session = MagicMock()
    session.run.return_value.data.return_value = records()

    verify_identity_constraints(session)

    session.run.assert_called_once_with("SHOW CONSTRAINTS")


def test_read_only_verification_rejects_missing_and_mismatched_constraints():
    missing = MagicMock()
    missing.run.return_value.data.return_value = records()[:-1]
    with pytest.raises(RuntimeError, match="verification failed: missing"):
        verify_identity_constraints(missing)

    mismatched_records = records()
    mismatched_records[0]["properties"] = ["wrong_id"]
    mismatched = MagicMock()
    mismatched.run.return_value.data.return_value = mismatched_records
    with pytest.raises(RuntimeError, match="unexpected definition"):
        verify_identity_constraints(mismatched)


def test_database_errors_propagate():
    session = MagicMock()
    session.run.side_effect = RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        initialize_constraints(session)


def test_show_constraints_errors_propagate():
    session = MagicMock()
    session.run.side_effect = [
        *([MagicMock()] * len(ENTITY_ID_FIELDS)),
        RuntimeError("SHOW CONSTRAINTS failed"),
    ]

    with pytest.raises(RuntimeError, match="SHOW CONSTRAINTS failed"):
        initialize_constraints(session)
