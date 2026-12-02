from dataclasses import FrozenInstanceError
from unittest.mock import Mock

import pytest
from neo4j.exceptions import ServiceUnavailable
from neo4j.time import Date

from graphrag import graph_retriever as retrieval
from graphrag.retrieval_models import ChainTermination, CoverageAssessment, IssueCode, LookupStatus


def _session(responses):
    tx = Mock()
    tx.run.side_effect = lambda query, **params: iter(responses[query])
    session = Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    return session, tx


def _project():
    return [{"node": {"token": "private", "labels": ["Project"], "name": "Payroll", "status": "cancelled"}}]


def _employee(identifier, *, matches=1, labels=None):
    return {
        "id": identifier, "token": f"token-{identifier}", "labels": ["Employee"] if labels is None else labels,
        "matches": matches, "first_name": "Ada", "last_name": "Ng", "job_title": "Engineer",
    }


def _assignment(identifier, **kwargs):
    return {
        "endpoint": _employee(identifier, **kwargs), "edge_count": 1, "role": "Engineer",
        "allocation": 25.0, "start_date": Date(2026, 1, 1), "end_date": Date(2026, 2, 1),
    }


@pytest.mark.parametrize("identifier", [None, 42, "", "\ud800", "é" * 3841])
def test_invalid_id_never_opens_transaction(identifier):
    session = Mock()
    with pytest.raises(ValueError):
        retrieval.get_project_staffing(session, identifier)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("identifier", [" é  ' ", "é" * 3840])
def test_managed_callback_carries_timeout_and_binds_exact_id(identifier):
    session, tx = _session({retrieval._PROJECT_ANCHOR: []})
    result = retrieval.get_project_staffing(session, identifier)
    assert result.lookup == LookupStatus.NOT_FOUND
    callback = session.execute_read.call_args.args[0]
    assert callback.timeout == 5.0
    assert session.execute_read.call_args.kwargs == {}
    tx.run.assert_called_once_with(retrieval._PROJECT_ANCHOR, id=identifier)
    session.close.assert_not_called()
    with pytest.raises(FrozenInstanceError):
        result.lookup = LookupStatus.FOUND


@pytest.mark.parametrize(
    ("records", "status"),
    [
        (_project() * 2, LookupStatus.AMBIGUOUS_ANCHOR),
        ([{"node": {"labels": ["Project", "Extra"]}}], LookupStatus.MALFORMED_ANCHOR),
    ],
)
def test_bad_anchor_does_not_read_edges(records, status):
    session, tx = _session({retrieval._PROJECT_ANCHOR: records})
    assert retrieval.get_project_staffing(session, "p").lookup == status
    assert tx.run.call_count == 1


def test_database_failure_omits_raw_driver_exception():
    session = Mock()
    session.execute_read.side_effect = ServiceUnavailable("private server value")
    with pytest.raises(retrieval.RetrievalError, match=r"^Project staffing retrieval failed \(database\)$") as raised:
        retrieval.get_project_staffing(session, "private id")
    assert raised.value.__context__ is None
    session.close.assert_not_called()


def test_staffing_assesses_before_truncating_and_is_safe_to_retry():
    manager = _employee("z-manager")
    bad = _assignment("zz-invalid", matches=2)
    session, tx = _session({
        retrieval._PROJECT_ANCHOR: _project(),
        retrieval._OWNERS: [],
        retrieval._MANAGERS: [{"endpoint": manager, "edge_count": 1}],
        retrieval._ASSIGNMENTS: [_assignment(f"e{i:03}") for i in reversed(range(100))]
        + [_assignment("z-manager"), bad],
    })
    result = retrieval.get_project_staffing(session, "p")
    callback = session.execute_read.call_args.args[0]
    assert callback(tx) == result
    assert result.manager.employee.employee_id == "z-manager"
    assert result.manager.evidence.relationship_type == "MANAGES"
    assert len(result.assignments) == 100
    assert result.assignments[0].employee.employee_id == "e000"
    assert result.assignments[0].evidence.relationship_type == "WORKS_ON"
    assert result.truncated
    assert {issue.code for issue in result.issues} == {IssueCode.AMBIGUOUS_IDENTITY, IssueCode.MISSING_OWNER}


def test_staffing_rejects_conflicting_manager_and_malformed_or_duplicate_assignments():
    duplicate = {**_assignment("duplicate"), "edge_count": 2}
    malformed = {**_assignment("malformed"), "allocation": float("nan")}
    wrong_label = _assignment("wrong", labels=["Employee", "Extra"])
    session, _ = _session({
        retrieval._PROJECT_ANCHOR: _project(),
        retrieval._OWNERS: [],
        retrieval._MANAGERS: [
            {"endpoint": _employee("valid"), "edge_count": 1},
            {"endpoint": _employee(None), "edge_count": 1},
        ],
        retrieval._ASSIGNMENTS: [duplicate, malformed, wrong_label],
    })
    result = retrieval.get_project_staffing(session, "p")
    assert result.manager is None and not result.assignments and not result.truncated
    assert {issue.code: issue.count for issue in result.issues} == {
        IssueCode.CONFLICTING_EDGES: 1,
        IssueCode.DUPLICATE_EDGE: 1,
        IssueCode.MALFORMED_ENDPOINT: 2,
        IssueCode.MALFORMED_PROPERTIES: 1,
        IssueCode.MISSING_OWNER: 1,
    }


@pytest.mark.parametrize(
    ("boundary", "termination"),
    [
        ([], ChainTermination.MISSING_MANAGER),
        ([_employee("17")], ChainTermination.DEPTH_LIMIT),
        ([_employee("00")], ChainTermination.CYCLE),
        ([_employee("17", matches=2)], ChainTermination.AMBIGUOUS_IDENTITY),
        ([_employee("17"), _employee(None)], ChainTermination.AMBIGUOUS_MANAGER),
        ([_employee("17", labels=["Wrong"])], ChainTermination.MALFORMED_MANAGER),
    ],
)
def test_chain_checks_boundary_without_expanding_it(boundary, termination):
    session, tx = _session({})
    nodes = [_employee(f"{i:02}") for i in range(17)]
    next_nodes = {node["token"]: [following] for node, following in zip(nodes, nodes[1:])}
    next_nodes[nodes[-1]["token"]] = boundary

    def run(query, **params):
        if query == retrieval._EMPLOYEE_ANCHOR:
            return iter([{"node": nodes[0]}])
        assert query == retrieval._REPORTS_TO
        return iter({"node": node} for node in next_nodes[params["token"]])

    tx.run.side_effect = run
    result = retrieval.get_management_chain(session, "00")
    assert result.termination == termination
    assert [hop.manager.employee_id for hop in result.hops] == [f"{i:02}" for i in range(1, 17)]
    assert result.hops[-1].evidence.source.business_id == "15"
    assert result.hops[-1].evidence.target.business_id == "16"
    assert tx.run.call_count == 18


def _requirement(identifier, **kwargs):
    skill = {"id": identifier, "token": f"skill-{identifier}", "labels": ["Skill"], "matches": 1, "name": identifier}
    return {"skill": {**skill, **kwargs}, "proficiency": "intermediate"}


def _candidate(identifier, *skills, status="active", **kwargs):
    return {
        "employee": {**_employee(identifier, **kwargs), "employment_status": status},
        "skills": [{"token": f"skill-{name}", "proficiency": level, "edge_count": count} for name, level, count in skills],
    }


@pytest.mark.parametrize(
    ("requirements", "assessment", "issues"),
    [
        ([], CoverageAssessment.INDETERMINATE, {IssueCode.MISSING_REQUIREMENTS}),
        ([_requirement("sql", matches=2)], CoverageAssessment.INDETERMINATE, {IssueCode.AMBIGUOUS_IDENTITY}),
        ([_requirement("sql")] * 2, CoverageAssessment.INDETERMINATE, {IssueCode.DUPLICATE_EDGE}),
        ([_requirement("sql", labels=["Technology"])], CoverageAssessment.INDETERMINATE, {IssueCode.MALFORMED_ENDPOINT}),
        ([_requirement(f"skill-{i}") for i in range(51)], CoverageAssessment.REQUIREMENT_LIMIT, set()),
    ],
)
def test_unassessable_requirements_do_not_query_candidates(requirements, assessment, issues):
    session, tx = _session({retrieval._PROJECT_ANCHOR: _project(), retrieval._REQUIREMENTS: requirements})
    result = retrieval.get_recorded_skill_coverage(session, "p")
    assert result.assessment == assessment
    assert not result.requirements and not result.candidates and not result.truncated
    assert {issue.code for issue in result.issues} == issues
    assert tx.run.call_count == 2
    assert tx.run.call_args.kwargs["edge_limit"] == 51


def test_coverage_qualifies_all_requirements_before_applying_the_limit():
    matched = (("sql", "intermediate", 1), ("api", "expert", 1))
    session, tx = _session({
        retrieval._PROJECT_ANCHOR: _project(),
        retrieval._REQUIREMENTS: [_requirement("sql"), _requirement("api")],
        retrieval._SKILL_CANDIDATES: [
            _candidate("a-beginner", ("sql", "beginner", 1), matched[1]),
            _candidate("b-partial", matched[0]),
            _candidate("c-inactive", *matched, status="inactive"),
            _candidate("d-duplicate-id", *matched, matches=2),
            *[_candidate(f"valid-{i:03}", *matched) for i in reversed(range(101))],
            _candidate("z-bad", matched[0], ("api", "expert", 2)),
            _candidate("zz-invalid", matched[0], ("api", ["expert"], 1)),
        ],
    })
    result = retrieval.get_recorded_skill_coverage(session, "p")
    assert result.assessment == CoverageAssessment.ASSESSED and result.truncated
    assert result.candidates[-1].employee.employee_id == "valid-099"
    assert [skill.requirement.skill_id for skill in result.candidates[0].skills] == ["api", "sql"]
    assert result.candidates[0].skills[0].evidence.source.business_id == "valid-000"
    assert result.candidates[0].skills[0].requirement.evidence.source.business_id == "p"
    assert {issue.code for issue in result.issues} == {
        IssueCode.AMBIGUOUS_IDENTITY, IssueCode.DUPLICATE_EDGE, IssueCode.MALFORMED_PROPERTIES,
    }
    assert tx.run.call_args.kwargs["skill_tokens"] == ["skill-api", "skill-sql"]
