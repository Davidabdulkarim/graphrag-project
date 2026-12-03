from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest
from neo4j.exceptions import ServiceUnavailable

from graphrag import graph_retriever as retrieval
from graphrag.retrieval_models import (
    DataIssue,
    EmployeeSummary,
    EntityCandidate,
    EntityIdentity,
    EntityMatchBasis,
    EntityResolutionStatus,
    IssueCode,
    ProjectSummary,
)
from graphrag.synthetic_data.schema import ProjectStatus


def _session(rows):
    tx = Mock()
    tx.run.side_effect = lambda *args, **kwargs: iter({"node": row} for row in rows)
    session = Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    return session, tx


@pytest.mark.parametrize(
    ("entity_type", "identifier", "match_by"),
    [
        ("Department", "id-1", "id"),
        ("employee", "id-1", "id"),
        (None, "id-1", "id"),
        ("Employee", "id-1", "guess"),
        ("Employee", "id-1", None),
        ("Employee", 42, "id"),
        ("Project", "", "id"),
        ("Project", "\ud800", "id"),
        ("Project", "\u00e9" * 3841, "id"),
    ],
)
def test_invalid_exact_id_request_never_opens_transaction(entity_type, identifier, match_by):
    session = Mock()
    with pytest.raises(ValueError):
        retrieval.resolve_entity(session, entity_type, identifier, match_by=match_by)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("identifier", [" e\u0301  ' ", " ", "\u00e9" * 3840])
def test_missing_exact_id_preserves_input_and_uses_managed_read(identifier):
    session, tx = _session([])

    result = retrieval.resolve_entity(session, "Project", identifier, match_by="id")

    assert result.status == EntityResolutionStatus.NOT_FOUND
    assert result.candidates == result.issues == ()
    assert result.truncated is False
    callback = session.execute_read.call_args.args[0]
    assert callback.timeout == 5.0
    tx.run.assert_called_once_with(retrieval._PROJECT_ANCHOR, id=identifier)
    session.close.assert_not_called()


@pytest.mark.parametrize(
    ("entity_type", "query", "row", "summary", "display_name"),
    [
        (
            "Employee", retrieval._EMPLOYEE_ANCHOR,
            {"id": "key", "first_name": "Ada", "last_name": "Ng", "job_title": "Engineer"},
            EmployeeSummary("key", "Ada", "Ng", "Engineer"), "Ada Ng",
        ),
        (
            "Project", retrieval._PROJECT_ANCHOR, {"name": "Payroll", "status": "cancelled"},
            ProjectSummary("key", "Payroll", ProjectStatus.CANCELLED), "Payroll",
        ),
    ],
)
def test_exact_id_returns_safe_immutable_candidate_and_is_retry_safe(entity_type, query, row, summary, display_name):
    session, tx = _session([{**row, "labels": [entity_type], "token": "internal-only"}])

    result = retrieval.resolve_entity(session, entity_type, "key", match_by="id")

    assert result.status == EntityResolutionStatus.FOUND
    assert result.candidates == (EntityCandidate(EntityIdentity(entity_type, "key"), summary, EntityMatchBasis.EXACT_ID),)
    assert result.candidates[0].display_name == display_name
    assert result.issues == ()
    assert result.truncated is False
    assert "internal-only" not in repr(result)
    tx.run.assert_called_once_with(query, id="key")
    assert session.execute_read.call_args.args[0](tx) == result
    with pytest.raises(FrozenInstanceError):
        result.status = EntityResolutionStatus.NOT_FOUND
    with pytest.raises(FrozenInstanceError):
        result.candidates[0].match_basis = EntityMatchBasis.EXACT_ID


@pytest.mark.parametrize(
    ("entity_type", "rows", "issue"),
    [
        ("Project", [{"labels": ["Project", "Extra"]}], IssueCode.MALFORMED_ENDPOINT),
        (
            "Project", [{"labels": ["Project"], "name": "Payroll", "status": "unknown"}],
            IssueCode.MALFORMED_PROPERTIES,
        ),
        (
            "Employee", [{"labels": ["Employee"], "first_name": "Ada", "last_name": "Ng", "job_title": None}],
            IssueCode.MALFORMED_PROPERTIES,
        ),
        (
            "Project", [{"labels": ["Project"]}, {"labels": ["Project", "Extra"]}],
            IssueCode.AMBIGUOUS_IDENTITY,
        ),
    ],
)
def test_unusable_exact_id_is_indeterminate(entity_type, rows, issue):
    session, tx = _session(rows)

    result = retrieval.resolve_entity(session, entity_type, "key", match_by="id")

    assert result.status == EntityResolutionStatus.INDETERMINATE
    assert result.candidates == ()
    assert result.issues == (DataIssue(issue, 1),)
    assert result.truncated is False
    assert tx.run.call_count == 1


def test_exact_id_database_error_is_sanitized():
    session, tx = _session([])
    tx.run.side_effect = ServiceUnavailable("private server value")

    with pytest.raises(retrieval.RetrievalError, match=r"^Entity resolution failed \(database\)$") as raised:
        retrieval.resolve_entity(session, "Project", "private id", match_by="id")

    assert raised.value.__context__ is None
    session.close.assert_not_called()
