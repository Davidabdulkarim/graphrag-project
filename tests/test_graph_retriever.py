from collections import Counter
from dataclasses import FrozenInstanceError, replace
from datetime import date
from unittest.mock import Mock, call

import pytest
from neo4j.exceptions import ServiceUnavailable

from graphrag import graph_retriever as retrieval
from graphrag.llm.contracts import ToolCall
from graphrag.qa_evidence import EvidenceLedger, prepare_evidence
from graphrag.retrieval_models import (
    ChainTermination, CoverageAssessment, DataIssue, EdgeEvidence, EntityIdentity, IssueCode, LookupStatus,
)


def _session(responses):
    tx = Mock()
    tx.run.side_effect = lambda query, **params: iter(responses[query])
    session = Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    return session, tx


def _project(identifier):
    return [{"node": {"token": "private", "labels": ["Project"], "id": identifier, "name": "Payroll", "status": "cancelled"}}]


def _employee(identifier, *, matches=1, labels=None):
    return {
        "id": identifier, "token": f"token-{identifier}", "labels": ["Employee"] if labels is None else labels,
        "matches": matches, "first_name": "Ada", "last_name": "Ng", "job_title": "Engineer",
    }


def _assignment(identifier, **kwargs):
    return {
        "endpoint": _employee(identifier, **kwargs), "edge_count": 1, "role": "Engineer",
        "allocation": 25.0, "start_date": "2026-01-01", "end_date": "2026-02-01",
    }


def _organization_node(label, identifier, **fields):
    return {
        "id": identifier, "token": f"token-{identifier}", "labels": [label], "matches": 1, **fields,
    }


def _related(node, *, count=1, competing=False):
    return {"endpoint": node, "edge_count": count, "competing": competing}


_PROJECT_READS = (
    (retrieval.get_project_dependencies, retrieval._PROJECT_ANCHOR, retrieval.ProjectDependenciesResult),
    (retrieval.get_project_context, retrieval._PROJECT_CONTEXT_ANCHOR, retrieval.ProjectContextResult),
)


@pytest.mark.parametrize(("read", "anchor", "result_type"), _PROJECT_READS)
def test_project_reads_validate_and_short_circuit(read, anchor, result_type):
    session = Mock()
    for identifier in ("", None, 42, "\ud800", "é" * 3841):
        with pytest.raises(ValueError):
            read(session, identifier)
    session.execute_read.assert_not_called()

    identifier = " Exact ' e\u0301 "
    for status, rows in (
        (LookupStatus.NOT_FOUND, []),
        (LookupStatus.AMBIGUOUS_ANCHOR, _project(identifier) * 2),
        (LookupStatus.MALFORMED_ANCHOR, [{"node": {**_project(identifier)[0]["node"], "status": None}}]),
        (LookupStatus.MALFORMED_ANCHOR, _project("wrong-id")),
        (LookupStatus.MALFORMED_ANCHOR, [
            {"node": {key: value for key, value in _project(identifier)[0]["node"].items() if key != "id"}}
        ]),
    ):
        session, tx = _session({anchor: rows})
        assert read(session, identifier) == result_type(status)
        tx.run.assert_called_once_with(anchor, id=identifier)
        assert session.execute_read.call_args.args[0].timeout == 5.0
        session.close.assert_not_called()

    session, tx = _session({})
    node = {**_project(identifier)[0]["node"], "description": None, "priority": None, "start_date": None, "end_date": None}
    tx.run.side_effect = [iter([{"node": node}]), ServiceUnavailable("private server value")]
    with pytest.raises(retrieval.RetrievalError, match=r"retrieval failed \(database\)$") as raised:
        read(session, identifier)
    assert raised.value.__context__ is None
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("count", [100, 101])
def test_project_dependencies_direction_sorting_and_self_loop(count):
    rows = [
        _related(_organization_node("Project", f"p{i:03}", name="Project", status="cancelled"))
        for i in reversed(range(count))
    ]
    loop = _related({**rows[0]["endpoint"], "id": "anchor", "token": "private"}, count=2)
    session, tx = _session({
        retrieval._PROJECT_ANCHOR: _project("anchor"),
        retrieval._PREREQUISITES: [*rows, loop],
        retrieval._DEPENDENTS: [rows[-1], loop],
    })
    result = retrieval.get_project_dependencies(session, "anchor")
    assert [item.project.project_id for item in result.prerequisites] == [f"p{i:03}" for i in range(100)]
    assert result.prerequisites_truncated == (count == 101)
    assert not result.dependents_truncated
    anchor, other = EntityIdentity("Project", "anchor"), EntityIdentity("Project", "p000")
    assert result.prerequisites[0].evidence == EdgeEvidence(anchor, "DEPENDS_ON", other)
    assert result.dependents[0].evidence == EdgeEvidence(other, "DEPENDS_ON", anchor)
    assert result.issues == (
        DataIssue(IssueCode.DUPLICATE_EDGE, 1), DataIssue(IssueCode.INVALID_DEPENDENCY_EDGE, 1),
    )
    assert result.rejected_collections == {"prerequisites", "dependents"}
    assert tx.run.call_args_list == [
        call(retrieval._PROJECT_ANCHOR, id="anchor"),
        call(retrieval._PREREQUISITES, token="private"),
        call(retrieval._DEPENDENTS, token="private"),
    ]


def _context_responses(identifier="anchor", **metadata):
    node = {
        **_project(identifier)[0]["node"], "description": "Delivery", "priority": "high",
        "start_date": "2026-02-01", "end_date": "2026-02-01", **metadata,
    }
    return {
        retrieval._PROJECT_CONTEXT_ANCHOR: [{"node": node}],
        retrieval._OWNERS: [],
        retrieval._PROJECT_CLIENTS: [],
        retrieval._PROJECT_TECHNOLOGIES: [],
        retrieval._PROJECT_REQUIREMENTS: [],
    }


@pytest.mark.parametrize(("metadata", "expected"), [
    ({}, ("Delivery", "high", date(2026, 2, 1), date(2026, 2, 1), 0)),
    ({"description": "", "priority": "urgent", "end_date": "2026-01-01"}, (None, None, None, None, 3)),
    ({"start_date": None}, ("Delivery", "high", None, None, 1)),
    ({"end_date": "invalid"}, ("Delivery", "high", None, None, 1)),
])
def test_project_context_metadata_and_absent_relationships(metadata, expected):
    responses = _context_responses(**metadata)
    session, tx = _session(responses)
    result = retrieval.get_project_context(session, "anchor")
    assert result.details == retrieval.ProjectDetails(*expected[:4])
    assert result.clients == result.technologies == result.requirements == ()
    missing = (
        DataIssue(IssueCode.MISSING_OWNER, 1), DataIssue(IssueCode.MISSING_REQUIREMENTS, 1),
        DataIssue(IssueCode.MISSING_TECHNOLOGIES_USED, 1),
    )
    malformed = (DataIssue(IssueCode.MALFORMED_PROPERTIES, expected[4]),) if expected[4] else ()
    assert result.issues == malformed + missing
    assert result.rejected_collections == ({"details"} if expected[4] else set())
    assert tx.run.call_args_list == [
        call(retrieval._PROJECT_CONTEXT_ANCHOR, id="anchor"),
        *(call(query, token="private") for query in tuple(responses)[1:]),
    ]
    assert "budget" not in repr(result) and "currency" not in repr(result)
    assert all(field not in query for query in responses for field in ("budget", "currency"))


@pytest.mark.parametrize("count", [100, 101])
def test_project_context_caps_each_collection_after_validation(count):
    responses = _context_responses()
    responses[retrieval._OWNERS] = [
        _related(_organization_node("Department", identifier, name="Owner")) for identifier in ("a", "b")
    ]
    for query, label, fields in (
        (retrieval._PROJECT_CLIENTS, "Client", {"industry": "Industry", "country": "Country"}),
        (retrieval._PROJECT_TECHNOLOGIES, "Technology", {"category": "Category"}),
        (retrieval._PROJECT_REQUIREMENTS, "Skill", {}),
    ):
        responses[query] = [
            {**_related(_organization_node(label, identifier, name=identifier, **fields)), "proficiency": "advanced"}
            for identifier in (f"{i:03}" for i in reversed(range(count)))
        ]
        malformed = _organization_node(label, "zzz", name=None if label != "Skill" else "Skill", **fields)
        responses[query].append({**_related(malformed), "proficiency": "invalid"})
    session, _ = _session(responses)
    result = retrieval.get_project_context(session, "anchor")
    assert result.owner is None
    assert result.issues == (
        DataIssue(IssueCode.CONFLICTING_EDGES, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 3),
    )
    expected_ids = [f"{i:03}" for i in range(100)]
    assert [item.client_id for item in result.clients] == expected_ids
    assert [item.technology_id for item in result.technologies] == expected_ids
    assert [item.skill_id for item in result.requirements] == expected_ids
    assert result.clients_truncated == result.technologies_truncated == result.requirements_truncated == (count == 101)


_ORGANIZATION_READS = (
    (retrieval.get_direct_reports, retrieval._EMPLOYEE_ANCHOR, _employee("a"), retrieval.DirectReportsResult),
    (retrieval.get_employee_organization, retrieval._EMPLOYEE_ANCHOR, _employee("a"),
     retrieval.EmployeeOrganizationResult),
    (retrieval.get_department_organization, retrieval._DEPARTMENT_ANCHOR,
     _organization_node("Department", "a", name="Operations"), retrieval.DepartmentOrganizationResult),
)


@pytest.mark.parametrize(("read", "anchor", "node", "result_type"), _ORGANIZATION_READS)
@pytest.mark.parametrize("identifier", [None, 42, "", "\ud800", "\u00e9" * 3841])
def test_organization_invalid_id_stops_before_database(read, anchor, node, result_type, identifier):
    session = Mock()
    with pytest.raises(ValueError):
        read(session, identifier)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize(("read", "anchor", "node", "result_type"), _ORGANIZATION_READS)
@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("not_found", LookupStatus.NOT_FOUND),
        ("ambiguous", LookupStatus.AMBIGUOUS_ANCHOR),
        ("malformed_metadata", LookupStatus.MALFORMED_ANCHOR),
        ("wrong_id", LookupStatus.MALFORMED_ANCHOR),
        ("missing_id", LookupStatus.MALFORMED_ANCHOR),
    ],
)
def test_organization_anchor_failures_short_circuit(read, anchor, node, result_type, case, status):
    identifier = " e\u0301 ' "
    node = {**node, "id": identifier}
    rows = {
        "not_found": [],
        "ambiguous": [{"node": node}] * 2,
        "malformed_metadata": [{"node": {**node, "name": None, "job_title": None}}],
        "wrong_id": [{"node": {**node, "id": "wrong-id"}}],
        "missing_id": [{"node": {key: value for key, value in node.items() if key != "id"}}],
    }[case]
    session, tx = _session({anchor: rows})
    assert read(session, identifier) == result_type(status)
    assert session.execute_read.call_args.args[0].timeout == 5.0
    tx.run.assert_called_once_with(anchor, id=identifier)
    session.close.assert_not_called()


@pytest.mark.parametrize(("read", "anchor", "node", "result_type"), _ORGANIZATION_READS)
def test_organization_database_error_after_anchor_is_sanitized(read, anchor, node, result_type):
    session, tx = _session({})
    prior_reads = {
        retrieval.get_direct_reports: [],
        retrieval.get_employee_organization: [[_related(_organization_node("Department", "d", name="Engineering"))]],
        retrieval.get_department_organization: [[_related(_employee("leader"))], [], []],
    }[read]
    tx.run.side_effect = [
        iter([{"node": {**node, "id": "private id"}}]),
        *map(iter, prior_reads),
        ServiceUnavailable("private server value"),
    ]
    with pytest.raises(retrieval.RetrievalError, match=r"retrieval failed \(database\)$") as raised:
        read(session, "private id")
    assert raised.value.__context__ is None
    assert "private" not in str(raised.value)
    assert tx.run.call_count == 2 + len(prior_reads)
    session.close.assert_not_called()


@pytest.mark.parametrize("valid_count", [0, 100, 101])
def test_direct_reports_validates_before_sorting_and_capping(valid_count):
    identifier = "manager"
    manager = _employee(identifier)
    rows = [_related(_employee(f"report-{i:03}")) for i in reversed(range(valid_count))]
    if valid_count:
        rows += [
            _related(_employee("z-ambiguous", matches=2)),
            _related(_employee("z-conflict"), competing=True),
            _related(_employee("z-duplicate"), count=2),
            _related({**_employee("z-ceo"), "job_title": "CEO"}, competing=True),
            _related(manager, count=2),
        ]
    session, tx = _session({retrieval._EMPLOYEE_ANCHOR: [{"node": manager}], retrieval._DIRECT_REPORTS: rows})
    result = retrieval.get_direct_reports(session, identifier)
    assert result.lookup == LookupStatus.FOUND
    assert result.manager.employee_id == identifier
    assert [item.employee.employee_id for item in result.reports] == [
        f"report-{i:03}" for i in range(min(valid_count, 100))
    ]
    assert result.truncated == (valid_count == 101)
    assert tx.run.call_args_list == [
        call(retrieval._EMPLOYEE_ANCHOR, id=identifier), call(retrieval._DIRECT_REPORTS, token=manager["token"]),
    ]
    assert session.execute_read.call_args.args[0](tx) == result
    if not valid_count:
        assert result.issues == ()
        assert not result.rejected_collections
        return
    assert result.rejected_collections == {"reports"}
    assert result.issues == (
        DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1), DataIssue(IssueCode.CONFLICTING_EDGES, 2),
        DataIssue(IssueCode.DUPLICATE_EDGE, 2), DataIssue(IssueCode.INVALID_REPORTING_EDGE, 2),
    )
    assert result.reports[0].evidence == EdgeEvidence(
        EntityIdentity("Employee", "report-000"), "REPORTS_TO", EntityIdentity("Employee", identifier),
    )
    with pytest.raises(FrozenInstanceError):
        result.reports[0].employee = result.manager


@pytest.mark.parametrize(("fields", "endpoint_issue", "invalid_reporting"), [
    ({"first_name": None}, IssueCode.MALFORMED_PROPERTIES, True),
    ({"matches": 2}, IssueCode.AMBIGUOUS_IDENTITY, True),
    ({"id": None, "matches": 0}, IssueCode.MALFORMED_ENDPOINT, True),
    ({"labels": ["Employee", "Extra"]}, IssueCode.MALFORMED_ENDPOINT, True),
    ({"labels": ["Unexpected"]}, IssueCode.MALFORMED_ENDPOINT, False),
    ({"job_title": None}, IssueCode.MALFORMED_PROPERTIES, False),
])
def test_direct_reports_validates_reporting_evidence_independently(fields, endpoint_issue, invalid_reporting):
    manager = _employee("manager")
    endpoint = {**_employee("candidate"), "job_title": "CEO", **fields}
    session, _ = _session({
        retrieval._EMPLOYEE_ANCHOR: [{"node": manager}],
        retrieval._DIRECT_REPORTS: [_related(endpoint), _related(_employee("valid"))],
    })

    result = retrieval.get_direct_reports(session, "manager")

    assert [item.employee.employee_id for item in result.reports] == ["valid"]
    expected_issues = [endpoint_issue]
    if invalid_reporting:
        expected_issues.append(IssueCode.INVALID_REPORTING_EDGE)
    assert result.issues == tuple(DataIssue(code, 1) for code in sorted(expected_issues))


def test_direct_reports_counts_reporting_and_edge_issues_per_ambiguous_group():
    manager = _employee("manager")
    ceo = {**_employee("ceo", matches=2), "job_title": "CEO"}
    session, _ = _session({
        retrieval._EMPLOYEE_ANCHOR: [{"node": manager}],
        retrieval._DIRECT_REPORTS: [_related(ceo, count=2, competing=True)],
    })

    result = retrieval.get_direct_reports(session, "manager")

    assert result.reports == ()
    assert result.issues == (
        DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1),
        DataIssue(IssueCode.CONFLICTING_EDGES, 1),
        DataIssue(IssueCode.DUPLICATE_EDGE, 1),
        DataIssue(IssueCode.INVALID_REPORTING_EDGE, 1),
    )


def test_employee_organization_preserves_independent_office_and_counts_missing_links():
    office = _organization_node("Office", "o", name="Headquarters", city="Stockholm", country="Sweden")
    responses = {
        retrieval._EMPLOYEE_ANCHOR: [{"node": _employee("e")}],
        retrieval._EMPLOYEE_DEPARTMENT: [
            _related(_organization_node("Department", "d", name="Engineering")),
            _related(_organization_node("Department", "extra", name="Operations"), count=2),
        ],
        retrieval._EMPLOYEE_BASE_OFFICE: [_related(office)],
    }
    session, tx = _session(responses)
    result = retrieval.get_employee_organization(session, "e")
    assert result.employee.employee_id == "e"
    assert result.department is None
    assert result.office.office == retrieval.OfficeSummary("o", "Headquarters", "Stockholm", "Sweden")
    assert result.office.evidence == EdgeEvidence(EntityIdentity("Employee", "e"), "BASED_AT", EntityIdentity("Office", "o"))
    assert result.issues == (DataIssue(IssueCode.CONFLICTING_EDGES, 1), DataIssue(IssueCode.DUPLICATE_EDGE, 1))
    assert result.rejected_collections == {"department"}
    assert tx.run.call_count == 3
    responses[retrieval._EMPLOYEE_DEPARTMENT] = []
    responses[retrieval._EMPLOYEE_BASE_OFFICE] = []
    assert retrieval.get_employee_organization(session, "e").issues == (
        DataIssue(IssueCode.MISSING_BASE_OFFICE, 1), DataIssue(IssueCode.MISSING_DEPARTMENT, 1),
    )


def test_department_selection_retains_only_the_visible_prefix_and_overflow_sentinel():
    rows = (_related(_employee(f"e{i:03}")) for i in reversed(range(500)))
    _, tx = _session({retrieval._DEPARTMENT_MEMBERS: rows})
    selected, seen = retrieval._department_endpoints(
        tx, retrieval._DEPARTMENT_MEMBERS, "token-d", "Employee", Counter(), *retrieval._EMPLOYEE_FIELDS,
        rejected=set(), collection="members", include=lambda collection, key: key >= "e100",
    )
    assert seen and [node["id"] for node in selected] == [f"e{i:03}" for i in range(100, 201)]


@pytest.mark.parametrize("overflow", ["members", "offices", "projects"])
@pytest.mark.parametrize("extra", [1, 401])
def test_department_organization_caps_collections_independently(overflow, extra):
    def indices(collection):
        return reversed(range(100 + (extra if overflow == collection else 0)))

    leader = _employee(f"member-{next(indices('members')):03}")
    responses = {
        retrieval._DEPARTMENT_ANCHOR: [{"node": _organization_node("Department", "d", name="Operations")}],
        retrieval._DEPARTMENT_LEADER: [_related(leader)],
        retrieval._DEPARTMENT_MEMBERS: [
            _related(_employee(f"member-{i:03}")) for i in indices("members")
        ],
        retrieval._DEPARTMENT_OFFICES: [
            _related(_organization_node("Office", f"office-{i:03}", name="HQ", city="Oslo", country="Norway"))
            for i in indices("offices")
        ],
        retrieval._DEPARTMENT_PROJECTS: [
            _related(_organization_node("Project", f"project-{i:03}", name="Payroll", status="cancelled"))
            for i in indices("projects")
        ] + [_related(_organization_node("Project", "z-invalid", name="Bad", status="unknown"), competing=True)],
    }
    session, tx = _session(responses)
    result = retrieval.get_department_organization(session, "d")
    assert result.leader.employee.employee_id == leader["id"]
    assert result.issues == (DataIssue(IssueCode.CONFLICTING_EDGES, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1))
    assert result.rejected_collections == {"projects"}
    assert [item.employee.employee_id for item in result.members] == [f"member-{i:03}" for i in range(100)]
    assert [item.office.office_id for item in result.offices] == [f"office-{i:03}" for i in range(100)]
    assert [item.project.project_id for item in result.projects] == [f"project-{i:03}" for i in range(100)]
    for collection in ("members", "offices", "projects"):
        assert getattr(result, f"{collection}_truncated") == (collection == overflow)
    assert tx.run.call_args_list == [
        call(retrieval._DEPARTMENT_ANCHOR, id="d"),
        *(call(query, token="token-d") for query in tuple(responses)[1:]),
    ]


def test_department_organization_reports_absent_required_edges():
    session, _ = _session({
        retrieval._DEPARTMENT_ANCHOR: [{"node": _organization_node("Department", "d", name="Engineering")}],
        retrieval._DEPARTMENT_LEADER: [],
        retrieval._DEPARTMENT_MEMBERS: [],
        retrieval._DEPARTMENT_OFFICES: [],
        retrieval._DEPARTMENT_PROJECTS: [],
    })
    assert retrieval.get_department_organization(session, "d") == retrieval.DepartmentOrganizationResult(
        LookupStatus.FOUND, retrieval.DepartmentSummary("d", "Engineering"),
        issues=(DataIssue(IssueCode.MISSING_DEPARTMENT_LEADER, 1), DataIssue(IssueCode.MISSING_DEPARTMENT_OFFICE, 1)),
    )


def test_department_leader_membership_warning_stays_out_of_project_coverage():
    session, _ = _session({
        retrieval._DEPARTMENT_ANCHOR: [{"node": _organization_node("Department", "d", name="Engineering")}],
        retrieval._DEPARTMENT_LEADER: [_related(_employee("leader"))],
        retrieval._DEPARTMENT_MEMBERS: [],
        retrieval._DEPARTMENT_OFFICES: [_related(
            _organization_node("Office", "office", name="Office", city="Oslo", country="NO")
        )],
        retrieval._DEPARTMENT_PROJECTS: [],
    })
    result = retrieval.get_department_organization(session, "d")
    assert result.issues == (DataIssue(IssueCode.LEADER_MEMBERSHIP_MISMATCH, 1),)
    assert not result.rejected_collections
    ledger = EvidenceLedger()
    staged = ledger.stage_result(
        ToolCall("department", "get_department_organization", {}), prepare_evidence(result),
    )
    anchor = retrieval.EntityIdentity("Department", "d")
    projects = staged.evidence_view(anchor=anchor, collections=frozenset({"projects"}))
    members = staged.evidence_view(anchor=anchor, collections=frozenset({"members"}))
    assert staged.topic_omissions == {"members"}
    assert projects.covered_collections == {"projects"}
    assert projects.empty_collections == ("projects",)
    assert members.missing_collections == ("members",)
    assert not members.empty_collections
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    excerpt, = ledger.excerpts((projects.anchor_ref,))
    assert "leader_membership_mismatch" in excerpt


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
        (_project("p") * 2, LookupStatus.AMBIGUOUS_ANCHOR),
        ([{"node": {"labels": ["Project", "Extra"]}}], LookupStatus.MALFORMED_ANCHOR),
        (_project("wrong-id"), LookupStatus.MALFORMED_ANCHOR),
        (
            [{"node": {key: value for key, value in _project("p")[0]["node"].items() if key != "id"}}],
            LookupStatus.MALFORMED_ANCHOR,
        ),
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


@pytest.mark.parametrize("identifier", [None, 42, "", "\ud800", "\u00e9" * 3841])
def test_employee_projects_rejects_invalid_id_before_read(identifier):
    session = Mock()
    with pytest.raises(ValueError):
        retrieval.get_employee_projects(session, identifier)
    session.execute_read.assert_not_called()


@pytest.mark.parametrize(
    ("records", "status"),
    [
        ([], LookupStatus.NOT_FOUND),
        ([{"node": _employee("e")}] * 2, LookupStatus.AMBIGUOUS_ANCHOR),
        ([{"node": _employee(" \u00e9 ' ", labels=["Employee", "Extra"])}], LookupStatus.MALFORMED_ANCHOR),
        ([{"node": {**_employee(" \u00e9 ' "), "job_title": None}}], LookupStatus.MALFORMED_ANCHOR),
        ([{"node": _employee("wrong-id")}], LookupStatus.MALFORMED_ANCHOR),
        (
            [{"node": {key: value for key, value in _employee(" \u00e9 ' ").items() if key != "id"}}],
            LookupStatus.MALFORMED_ANCHOR,
        ),
    ],
)
def test_employee_projects_short_circuits_anchor_failures(records, status):
    identifier = " \u00e9 ' "
    session, tx = _session({retrieval._EMPLOYEE_ANCHOR: records})
    assert retrieval.get_employee_projects(session, identifier) == retrieval.EmployeeProjectsResult(status)
    assert session.execute_read.call_args.args[0].timeout == 5.0
    tx.run.assert_called_once_with(retrieval._EMPLOYEE_ANCHOR, id=identifier)
    session.close.assert_not_called()


def test_employee_projects_sanitizes_failure_after_anchor():
    session, tx = _session({})
    tx.run.side_effect = [iter([{"node": _employee("e")}]), ServiceUnavailable("private server value")]
    with pytest.raises(retrieval.RetrievalError, match=r"^Employee projects retrieval failed \(database\)$") as raised:
        retrieval.get_employee_projects(session, "e")
    assert raised.value.__context__ is None
    assert tx.run.call_count == 2
    session.close.assert_not_called()


@pytest.mark.parametrize("valid_count", [100, 101])
def test_employee_projects_assesses_groups_before_capping(valid_count):
    def row(identifier, **properties):
        return {
            **_assignment("unused"),
            "endpoint": {
                "id": identifier, "labels": ["Project"], "matches": 1,
                "name": "Payroll", "status": "cancelled",
            },
            **properties,
        }

    session, tx = _session({
        retrieval._EMPLOYEE_ANCHOR: [{"node": _employee("e")}],
        retrieval._EMPLOYEE_PROJECTS: [
            row(f"p{index:03}") for index in reversed(range(valid_count))
        ] + [
            row("zz-duplicate", edge_count=2, allocation=None),
            row("zz-allocation", allocation=float("nan")),
            row("zz-date", start_date="2027-01-01"),
        ],
    })
    result = retrieval.get_employee_projects(session, "e")
    tx.run.assert_called_with(retrieval._EMPLOYEE_PROJECTS, token="token-e")
    assert session.execute_read.call_args.args[0](tx) == result
    assert result.lookup == LookupStatus.FOUND
    assert [item.project.project_id for item in result.assignments] == [f"p{i:03}" for i in range(100)]
    assert result.assignments[0].project.status == "cancelled"
    assert result.assignments[0].evidence == retrieval._edge("Employee", "e", "WORKS_ON", "Project", "p000")
    assert result.rejected_collections == {"assignments"}
    assert result.truncated == (valid_count == 101)
    assert [(issue.code, issue.count) for issue in result.issues] == [
        (IssueCode.DUPLICATE_EDGE, 1), (IssueCode.MALFORMED_PROPERTIES, 2),
    ]


@pytest.mark.parametrize(
    ("read", "query", "label", "collection", "id_field", "kind"),
    [
        (retrieval.get_employee_skills, retrieval._EMPLOYEE_SKILLS,
         "Skill", "skills", "skill_id", "HAS_SKILL"),
        (retrieval.get_employee_technologies, retrieval._EMPLOYEE_TECHNOLOGIES,
         "Technology", "technologies", "technology_id", "HAS_EXPERIENCE_WITH"),
    ],
    ids=["employee_skills", "employee_technologies"],
)
@pytest.mark.parametrize("valid_count", [100, 101])
def test_employee_experience_validates_and_caps(read, query, label, collection, id_field, kind, valid_count):
    def row(identifier, years, *, category="Engineering", edge_count=1):
        return {
            "endpoint": {"id": identifier, "labels": [label], "matches": 1, "name": "Example", "category": category},
            "edge_count": edge_count, "years_experience": years, "proficiency": "advanced",
        }

    invalid_years = [None, -1, "2", True, float("inf"), float("nan")]
    invalid = [row(f"zz-bad-years-{i}", years) for i, years in enumerate(invalid_years)]
    invalid.extend([row("zz-missing-category", 2, category=None), row("zz-duplicate", None, edge_count=2)])
    if label == "Skill":
        invalid.append({**row("zz-bad-proficiency", 3), "proficiency": "unknown"})
    session, _ = _session({
        retrieval._EMPLOYEE_ANCHOR: [{"node": _employee("e")}],
        query: [row(f"{i:03}", i / 2 if i else 0) for i in reversed(range(valid_count))] + invalid,
    })
    result = read(session, "e")
    items = getattr(result, collection)
    assert result.lookup == LookupStatus.FOUND
    assert [getattr(item, id_field) for item in items] == [f"{i:03}" for i in range(100)]
    assert [(type(item.years_experience), item.years_experience) for item in items[:2]] == [(float, 0.0), (float, 0.5)]
    if label == "Skill":
        assert items[0].proficiency is retrieval.Proficiency.ADVANCED
    assert items[0].evidence == retrieval._edge("Employee", "e", kind, label, "000")
    assert result.truncated == (valid_count == 101)
    assert [(issue.code, issue.count) for issue in result.issues] == [
        (IssueCode.DUPLICATE_EDGE, 1), (IssueCode.MALFORMED_PROPERTIES, len(invalid) - 1),
    ]
    assert result.rejected_collections == {collection}


def test_staffing_assesses_before_truncating_and_is_safe_to_retry():
    manager = _employee("z-manager")
    bad = _assignment("zz-invalid", matches=2)
    session, tx = _session({
        retrieval._PROJECT_ANCHOR: _project("p"),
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
    assert result.rejected_collections == {"assignments"}


def test_staffing_rejects_conflicting_manager_and_malformed_or_duplicate_assignments():
    duplicate = {**_assignment("duplicate"), "edge_count": 2}
    malformed = {**_assignment("malformed"), "allocation": float("nan")}
    wrong_label = _assignment("wrong", labels=["Employee", "Extra"])
    session, _ = _session({
        retrieval._PROJECT_ANCHOR: _project("p"),
        retrieval._OWNERS: [],
        retrieval._MANAGERS: [
            {"endpoint": _employee("valid"), "edge_count": 1},
            {"endpoint": _employee(None), "edge_count": 1},
        ],
        retrieval._ASSIGNMENTS: [duplicate, malformed, wrong_label],
    })
    result = retrieval.get_project_staffing(session, "p")
    assert result.manager is None and not result.assignments and not result.truncated
    assert result.rejected_collections == {"manager", "assignments"}
    assert {issue.code: issue.count for issue in result.issues} == {
        IssueCode.CONFLICTING_EDGES: 1,
        IssueCode.DUPLICATE_EDGE: 1,
        IssueCode.MALFORMED_ENDPOINT: 2,
        IssueCode.MALFORMED_PROPERTIES: 1,
        IssueCode.MISSING_OWNER: 1,
    }


def test_staffing_separates_rejected_collections_with_identical_mixed_diagnostics():
    bad_owner = _related(_organization_node("Department", "d", name=None))
    responses = {
        retrieval._PROJECT_ANCHOR: _project("p"),
        retrieval._MANAGERS: [_related(_employee("m"))],
        retrieval._ASSIGNMENTS: [_assignment("m")],
    }
    owner_session, _ = _session({**responses, retrieval._OWNERS: [{**bad_owner, "edge_count": 2}]})
    mixed_session, _ = _session({
        **responses,
        retrieval._OWNERS: [bad_owner],
        retrieval._ASSIGNMENTS: [*responses[retrieval._ASSIGNMENTS], {**_assignment("a"), "edge_count": 2}],
    })
    owner_only = retrieval.get_project_staffing(owner_session, "p")
    mixed = retrieval.get_project_staffing(mixed_session, "p")
    assert owner_only.issues == (
        DataIssue(IssueCode.DUPLICATE_EDGE, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),
    )
    assert owner_only.owner is None
    assert owner_only.manager.employee.employee_id == "m"
    assert [item.employee.employee_id for item in owner_only.assignments] == ["m"]
    assert not owner_only.truncated
    assert owner_only.rejected_collections == {"owner"}
    assert mixed.rejected_collections == {"owner", "assignments"}
    assert replace(owner_only, rejected_collections=mixed.rejected_collections) == mixed
    for result in (owner_only, mixed):
        call = ToolCall("staffing", "get_project_staffing", {})
        staged = EvidenceLedger().stage_result(call, prepare_evidence(result))
        assert staged.omitted_collections == result.rejected_collections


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
    if termination in (ChainTermination.MISSING_MANAGER, ChainTermination.DEPTH_LIMIT):
        assert not result.rejected_collections
    else:
        assert result.rejected_collections == {"hops"}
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
    session, tx = _session({retrieval._PROJECT_ANCHOR: _project("p"), retrieval._REQUIREMENTS: requirements})
    result = retrieval.get_recorded_skill_coverage(session, "p")
    assert result.assessment == assessment
    assert not result.requirements and not result.candidates and not result.truncated
    assert {issue.code for issue in result.issues} == issues
    assert result.rejected_collections == ({"requirements"} if requirements and issues else set())
    assert tx.run.call_count == 2
    assert tx.run.call_args.kwargs["edge_limit"] == 51


def test_coverage_qualifies_all_requirements_before_applying_the_limit():
    matched = (("sql", "intermediate", 1), ("api", "expert", 1))
    session, tx = _session({
        retrieval._PROJECT_ANCHOR: _project("p"),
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
    assert result.rejected_collections == {"candidates"}
    assert tx.run.call_args.kwargs["skill_tokens"] == ["skill-api", "skill-sql"]


@pytest.mark.parametrize(("candidate", "issues", "omitted"), [
    pytest.param(
        _candidate("other", ("sql", "expert", 1), ("api", "expert", 1), labels=["Project"]),
        (DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),), False, id="wrong-label",
    ),
    pytest.param(
        _candidate("other", ("sql", "expert", 1), ("api", "expert", 1), labels=[]),
        (DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),), False, id="unlabeled",
    ),
    pytest.param(
        _candidate("other", ("sql", "beginner", 2), ("api", None, 1), status=None, labels=["Project"]),
        (DataIssue(IssueCode.DUPLICATE_EDGE, 1), DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),
         DataIssue(IssueCode.MALFORMED_PROPERTIES, 2)),
        False, id="wrong-label-with-multiple-issues",
    ),
    pytest.param(
        _candidate("other", ("sql", "expert", 1), ("api", "expert", 1), labels=["Employee", "Extra"]),
        (DataIssue(IssueCode.MALFORMED_ENDPOINT, 1),), True, id="multi-label-employee",
    ),
    pytest.param(
        _candidate("other", ("sql", None, 1), ("api", "expert", 1), status="inactive", labels=["Extra", "Employee"]),
        (DataIssue(IssueCode.MALFORMED_ENDPOINT, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1)),
        False, id="multi-label-employee-independently-ineligible",
    ),
    pytest.param(
        _candidate("other", ("sql", "invalid", 1), ("api", "expert", 1), status="inactive"),
        (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),), False, id="inactive-with-malformed-proficiency",
    ),
    pytest.param(
        _candidate("other", ("sql", "invalid", 2), ("api", "expert", 1), status="on_leave"),
        (DataIssue(IssueCode.DUPLICATE_EDGE, 1),), False, id="on-leave-with-duplicate",
    ),
    pytest.param(
        _candidate("other", ("sql", "beginner", 1), ("api", "invalid", 1), matches=2),
        (DataIssue(IssueCode.AMBIGUOUS_IDENTITY, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1)),
        False, id="below-threshold-with-two-issues",
    ),
    pytest.param(
        _candidate("other", ("api", "invalid", 1)),
        (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),), False, id="missing-edge-with-malformed-edge",
    ),
    pytest.param(
        _candidate("other", ("sql", "invalid", 1), ("api", "expert", 1)),
        (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),), True, id="malformed-edge-is-present",
    ),
    pytest.param(
        _candidate("other", ("sql", "expert", 1), ("api", "expert", 1), status=None),
        (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),), True, id="unknown-status-is-not-disqualifying",
    ),
    pytest.param(
        _candidate("other", ("sql", "beginner", 2), ("api", "expert", 1)),
        (DataIssue(IssueCode.DUPLICATE_EDGE, 1),), True, id="duplicate-proficiency-is-not-disqualifying",
    ),
])
def test_coverage_reports_omissions_only_when_unusable_evidence_could_change_qualification(candidate, issues, omitted):
    session, _ = _session({
        retrieval._PROJECT_ANCHOR: _project("p"),
        retrieval._REQUIREMENTS: [_requirement("sql"), _requirement("api")],
        retrieval._SKILL_CANDIDATES: [candidate, _candidate("eligible", ("sql", "expert", 1), ("api", "expert", 1))],
    })
    result = retrieval.get_recorded_skill_coverage(session, "p")
    assert result.assessment == CoverageAssessment.ASSESSED
    assert result.issues == issues
    assert not result.truncated
    assert [item.employee.employee_id for item in result.candidates] == ["eligible"]
    assert [item.recorded_proficiency for item in result.candidates[0].skills] == ["expert", "expert"]
    expected = {"candidates"} if omitted else set()
    assert result.rejected_collections == expected

    staged = EvidenceLedger().stage_result(
        ToolCall("coverage", "get_recorded_skill_coverage", {}), prepare_evidence(result),
    )
    assert staged.omitted_collections == expected
    assert staged.result.payload["issues"] == [{"code": issue.code.value, "count": issue.count} for issue in issues]


@pytest.mark.parametrize(("status", "conclusive"), [("inactive", True), ("active", False)])
def test_coverage_empty_shortlist_uses_candidate_rejections(status, conclusive):
    session, _ = _session({
        retrieval._PROJECT_ANCHOR: _project("p"),
        retrieval._REQUIREMENTS: [_requirement("sql"), _requirement("api")],
        retrieval._SKILL_CANDIDATES: [
            _candidate("other", ("sql", "invalid", 1), ("api", "expert", 1), status=status),
        ],
    })
    result = retrieval.get_recorded_skill_coverage(session, "p")
    assert result.assessment == CoverageAssessment.ASSESSED
    assert result.candidates == ()
    assert not result.truncated
    assert result.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),)
    assert result.rejected_collections == (set() if conclusive else {"candidates"})

    ledger = EvidenceLedger()
    staged = ledger.stage_result(
        ToolCall("coverage", "get_recorded_skill_coverage", {}), prepare_evidence(result),
    )
    assert staged.result.payload["issues"] == [{"code": "malformed_properties", "count": 1}]
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    view = ledger.delivered_evidence(
        "coverage", anchor=EntityIdentity("Project", "p"), collections=frozenset({"candidates"}),
    )
    assert view.anchor_ref is not None
    assert view.empty_collections == (("candidates",) if conclusive else ())
    assert ("candidates" in view.covered_collections) == conclusive
    assert view.missing_collections == (() if conclusive else ("candidates",))

def test_context_separates_rejected_collections_with_identical_issue_counts():
    department = _organization_node("Department", "dep", name="Operations")
    owner = _related(department)
    responses = _context_responses("p")
    responses.update({
        retrieval._OWNERS: [owner],
        retrieval._PROJECT_CLIENTS: [_related(_organization_node("Client", "c", name="Client", industry="IT", country="SE"))],
        retrieval._PROJECT_TECHNOLOGIES: [_related(_organization_node("Technology", "t", name="Python", category="IT"))],
        retrieval._PROJECT_REQUIREMENTS: [
            {**_related(_organization_node("Skill", "s", name="SQL")), "proficiency": "intermediate"},
        ],
    })
    bad_client = _related(_organization_node("Client", "bad", name="Client", industry=None, country="SE"))
    bad_technology = _related(_organization_node("Technology", "bad", name="Python", category=None))
    bad_requirement = {**_related(_organization_node("Skill", "bad", name="SQL")), "proficiency": "invalid"}
    results = []
    for query, invalid, collection in (
        (retrieval._PROJECT_CLIENTS, bad_client, "clients"),
        (retrieval._PROJECT_TECHNOLOGIES, bad_technology, "technologies"),
        (retrieval._PROJECT_REQUIREMENTS, bad_requirement, "requirements"),
    ):
        session, _ = _session({**responses, query: [*responses[query], invalid]})
        result = retrieval.get_project_context(session, "p")
        assert result.rejected_collections == {collection}
        assert result.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),)
        assert result.clients and result.technologies and result.requirements
        assert not any((result.clients_truncated, result.technologies_truncated, result.requirements_truncated))
        results.append(replace(result, rejected_collections=frozenset()))
    assert results[0] == results[1] == results[2]

    session, _ = _session({
        **responses,
        retrieval._OWNERS: [owner, _related({**department, "id": "other", "token": "other"})],
        retrieval._PROJECT_REQUIREMENTS: [*responses[retrieval._PROJECT_REQUIREMENTS], bad_requirement],
    })
    result = retrieval.get_project_context(session, "p")
    assert result.rejected_collections == {"owner", "requirements"}
    assert result.issues == (
        DataIssue(IssueCode.CONFLICTING_EDGES, 1), DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),
    )


def test_department_separates_rejected_collections_with_identical_issue_counts():
    leader = _related(_employee("leader"))
    responses = {
        retrieval._DEPARTMENT_ANCHOR: [{"node": _organization_node("Department", "d", name="Operations")}],
        retrieval._DEPARTMENT_LEADER: [leader],
        retrieval._DEPARTMENT_MEMBERS: [leader],
        retrieval._DEPARTMENT_OFFICES: [_related(_organization_node("Office", "o", name="Office", city="Oslo", country="NO"))],
        retrieval._DEPARTMENT_PROJECTS: [_related(_organization_node("Project", "p", name="Project", status="active"))],
    }
    results = []
    for query, invalid, collection in (
        (retrieval._DEPARTMENT_MEMBERS, _related({**_employee("bad"), "job_title": None}), "members"),
        (retrieval._DEPARTMENT_OFFICES, _related(_organization_node("Office", "bad", name="Office", city=None, country="NO")), "offices"),
        (retrieval._DEPARTMENT_PROJECTS, _related(_organization_node("Project", "bad", name="Project", status="bad")), "projects"),
    ):
        session, _ = _session({**responses, query: [*responses[query], invalid]})
        result = retrieval.get_department_organization(session, "d")
        assert result.rejected_collections == {collection}
        assert result.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),)
        assert result.leader and result.members and result.offices and result.projects
        results.append(replace(result, rejected_collections=frozenset()))
    assert results[0] == results[1] == results[2]


def test_dependency_retry_discards_rejections_from_failed_attempt():
    bad = _related(_organization_node("Project", "bad", name="Bad", status="invalid"))
    good = _related(_organization_node("Project", "good", name="Good", status="active"))
    first_tx = Mock()
    first_tx.run.side_effect = [iter(_project("p")), iter([bad]), ServiceUnavailable("private server value")]
    _, second_tx = _session({
        retrieval._PROJECT_ANCHOR: _project("p"),
        retrieval._PREREQUISITES: [good],
        retrieval._DEPENDENTS: [bad],
    })
    session = Mock()

    def retry(callback):
        with pytest.raises(ServiceUnavailable):
            callback(first_tx)
        return callback(second_tx)

    session.execute_read.side_effect = retry
    result = retrieval.get_project_dependencies(session, "p")
    assert first_tx.run.call_count == 3
    assert result.prerequisites[0].project.project_id == "good"
    assert not result.dependents
    assert result.rejected_collections == frozenset({"dependents"})
    assert isinstance(result.rejected_collections, frozenset)
    assert result.issues == (DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),)
