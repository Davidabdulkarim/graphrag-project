from dataclasses import replace
from unittest.mock import Mock, call

import pytest

from graphrag import qa_tools as tools
from graphrag import retrieval_models as rm
from graphrag.graph_retriever import RetrievalError
from graphrag.llm.contracts import ToolCall, _portable_schema
from graphrag.qa_evidence import EvidenceLedger, prepare_evidence

EMPLOYEE = rm.EmployeeSummary("EMP-1", "Ada", "Ng", "Engineer")
PROJECT = rm.ProjectSummary("PRJ-1", "Platform", "active")
DEPARTMENT = rm.DepartmentSummary("DEP-1", "Operations")
EMPLOYEE_TOOL = "get_employee_skills"
FOUND = rm.LookupStatus.FOUND

OPERATIONS = {
    "get_employee_projects": "Employee",
    "get_employee_skills": "Employee",
    "get_employee_technologies": "Employee",
    "get_management_chain": "Employee",
    "get_direct_reports": "Employee",
    "get_employee_organization": "Employee",
    "get_project_staffing": "Project",
    "get_project_dependencies": "Project",
    "get_project_context": "Project",
    "get_recorded_skill_coverage": "Project",
    "get_department_organization": "Department",
}


def _retrieval_call(name=EMPLOYEE_TOOL, kind="id", reference="EMP-1"):
    return ToolCall("call-1", name, {"reference_kind": kind, "reference": reference})


def _candidate(label, identifier, basis=rm.EntityMatchBasis.EXACT_ID):
    summary = replace(EMPLOYEE, employee_id=identifier) if label == "Employee" else replace(PROJECT, project_id=identifier)
    return rm.EntityCandidate(rm.EntityIdentity(label, identifier), summary, basis)


def test_inconsistent_candidate_profile_cannot_authorize_selection_or_dispatch(monkeypatch):
    candidate = replace(_candidate("Employee", "EMP-1"), summary=replace(EMPLOYEE, employee_id="EMP-2"))
    result = rm.EntityResolutionResult(rm.EntityResolutionStatus.FOUND, (candidate,))
    operation = _stub_operation(monkeypatch, EMPLOYEE_TOOL, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    with pytest.raises(tools.ToolValidationError, match="not an available target"):
        tools.confirm_choice(EMPLOYEE_TOOL, result, candidate.identity)
    with pytest.raises(tools.ToolValidationError, match="Invalid resolved identity"):
        tools.dispatch_retrieval(
            Mock(), _retrieval_call(), intent=tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "id", "EMP-1"),
            evidence=EvidenceLedger(), resolve=Mock(return_value=result),
        )
    operation.assert_not_called()


def _retrieval_result(name, identifier):
    """Build a successful retrieval result with the requested anchor identity."""
    employee = rm.EmployeeSummary(identifier, "Ada", "Ng", "Engineer")
    project = rm.ProjectSummary(identifier, "Platform", "active")
    department = rm.DepartmentSummary(identifier, "Operations")

    results = {
        "get_employee_projects": rm.EmployeeProjectsResult(FOUND, employee),
        "get_employee_skills": rm.EmployeeSkillsResult(FOUND, employee),
        "get_employee_technologies": rm.EmployeeTechnologiesResult(FOUND, employee),
        "get_management_chain": rm.ManagementChainResult(FOUND, employee),
        "get_direct_reports": rm.DirectReportsResult(FOUND, employee),
        "get_employee_organization": rm.EmployeeOrganizationResult(FOUND, employee),
        "get_project_staffing": rm.ProjectStaffingResult(FOUND, project),
        "get_project_dependencies": rm.ProjectDependenciesResult(FOUND, project),
        "get_project_context": rm.ProjectContextResult(FOUND, project),
        "get_recorded_skill_coverage": rm.RecordedSkillCoverageResult(FOUND, project),
        "get_department_organization": rm.DepartmentOrganizationResult(FOUND, department),
    }

    return results[name]


def _stub_operation(monkeypatch, name, response):
    label, _, description = tools._RETRIEVAL[name]
    operation = Mock(return_value=response)
    monkeypatch.setitem(tools._RETRIEVAL, name, (label, operation, description))
    return operation


@pytest.mark.parametrize(("name", "label"), OPERATIONS.items())
def test_closed_registry_and_exact_allowlisted_dispatch(monkeypatch, name, label):
    assert {spec.name for spec in tools.RETRIEVAL_TOOLS} == set(OPERATIONS)
    assert tools.SUBMIT_ANSWER_TOOL.name == "submit_answer"
    assert tools.SUBMIT_ANSWER_TOOL.name not in tools._RETRIEVAL
    spec = next(spec for spec in tools.RETRIEVAL_TOOLS if spec.name == name)
    assert _portable_schema(spec.parameters)
    assert spec.parameters["additionalProperties"] is False
    assert set(spec.parameters["properties"]) == set(spec.parameters["required"]) == {"reference_kind", "reference"}
    kinds = spec.parameters["properties"]["reference_kind"]["enum"]
    assert set(kinds) == ({"id", "entity_ref"} if label == "Department" else {"id", "full_name", "entity_ref"})
    assert tools._RETRIEVAL[name][1] is getattr(tools.retrieval, name)
    identifier = " ID 🧭 "
    response = _retrieval_result(name, identifier)
    operation = _stub_operation(monkeypatch, name, response)
    resolved = rm.EntityResolutionResult(rm.EntityResolutionStatus.FOUND, (_candidate(label, identifier),))
    resolver = Mock(return_value=resolved)
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)
    session = Mock()
    assert tools.dispatch_retrieval(
        session, _retrieval_call(name, reference=identifier), evidence=EvidenceLedger(),
        intent=tools.TargetIntent(name, label, "id", identifier),
    ) is response
    assert operation.call_args_list == [call(session, identifier)]
    if label == "Department":
        resolver.assert_not_called()
    else:
        resolver.assert_called_once_with(session, label, identifier, match_by="id")


@pytest.mark.parametrize(("name", "label"), OPERATIONS.items())
def test_dispatch_rejects_conflicting_retrieval_identity(monkeypatch, name, label):
    identifier = "EXPECTED-ID"
    conflicting_identifier = "CONFLICTING-ID"

    response = _retrieval_result(name, conflicting_identifier)
    operation = _stub_operation(monkeypatch, name, response)

    resolved = rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND,
        (_candidate(label, identifier),),
    )
    resolver = Mock(return_value=resolved)
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)

    session = Mock()
    intent = tools.TargetIntent(name, label, "id", identifier)

    with pytest.raises(
        tools.ToolValidationError,
        match="Retrieval result conflicts with the authorized identity.",
    ):
        tools.dispatch_retrieval(
            session,
            _retrieval_call(name, reference=identifier),
            intent=intent,
            evidence=EvidenceLedger(),
        )

    operation.assert_called_once_with(session, identifier)

    if label == "Department":
        resolver.assert_not_called()
    else:
        resolver.assert_called_once_with(
            session, label, identifier, match_by="id"
        )


@pytest.mark.parametrize(("name", "returned_name"), [
    ("get_employee_skills", "get_project_staffing"),
    ("get_project_staffing", "get_department_organization"),
    ("get_department_organization", "get_employee_skills"),
])
def test_dispatch_rejects_conflicting_entity_type(
    monkeypatch, name, returned_name
):
    identifier = "SHARED-ID"
    label = OPERATIONS[name]

    response = _retrieval_result(returned_name, identifier)
    operation = _stub_operation(monkeypatch, name, response)

    resolved = rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND,
        (_candidate(label, identifier),),
    )
    resolver = Mock(return_value=resolved)
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)

    session = Mock()
    intent = tools.TargetIntent(name, label, "id", identifier)

    with pytest.raises(
        tools.ToolValidationError,
        match="Retrieval result conflicts with the authorized identity.",
    ):
        tools.dispatch_retrieval(
            session,
            _retrieval_call(name, reference=identifier),
            intent=intent,
            evidence=EvidenceLedger(),
        )

    operation.assert_called_once_with(session, identifier)


@pytest.mark.parametrize(("name", "response"), [
    ("get_employee_skills", rm.EmployeeSkillsResult(FOUND)),
    ("get_direct_reports", rm.DirectReportsResult(FOUND)),
    ("get_project_staffing", rm.ProjectStaffingResult(FOUND)),
    ("get_department_organization", rm.DepartmentOrganizationResult(FOUND)),
])
def test_dispatch_rejects_missing_anchor(monkeypatch, name, response):
    identifier = "EXPECTED-ID"
    label = OPERATIONS[name]

    operation = _stub_operation(monkeypatch, name, response)

    resolved = rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND,
        (_candidate(label, identifier),),
    )
    resolver = Mock(return_value=resolved)
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)

    session = Mock()
    intent = tools.TargetIntent(name, label, "id", identifier)

    with pytest.raises(
        tools.ToolValidationError,
        match="Retrieval result conflicts with the authorized identity.",
    ):
        tools.dispatch_retrieval(
            session,
            _retrieval_call(name, reference=identifier),
            intent=intent,
            evidence=EvidenceLedger(),
        )

    operation.assert_called_once_with(session, identifier)


@pytest.mark.parametrize("status", [
    rm.LookupStatus.NOT_FOUND,
    rm.LookupStatus.AMBIGUOUS_ANCHOR,
    rm.LookupStatus.MALFORMED_ANCHOR,
])
def test_dispatch_preserves_non_found_lookup_status(monkeypatch, status):
    name = "get_employee_skills"
    label = "Employee"
    identifier = "EXPECTED-ID"

    response = rm.EmployeeSkillsResult(status)
    operation = _stub_operation(monkeypatch, name, response)

    resolved = rm.EntityResolutionResult(
        rm.EntityResolutionStatus.FOUND,
        (_candidate(label, identifier),),
    )
    resolver = Mock(return_value=resolved)
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)

    session = Mock()
    intent = tools.TargetIntent(name, label, "id", identifier)

    result = tools.dispatch_retrieval(
        session,
        _retrieval_call(name, reference=identifier),
        intent=intent,
        evidence=EvidenceLedger(),
    )

    assert result is response
    assert result.lookup == status

    operation.assert_called_once_with(session, identifier)
    resolver.assert_called_once_with(
        session, label, identifier, match_by="id"
    )


@pytest.mark.parametrize(("tool_call", "intent"), [
    (_retrieval_call("evil"), tools.TargetIntent("evil", "Employee", "id", "EMP-1")),
    (_retrieval_call("submit_answer"), tools.TargetIntent("submit_answer", "Employee", "id", "EMP-1")),
    (ToolCall(" ", EMPLOYEE_TOOL, {}), None),
    (ToolCall("id", EMPLOYEE_TOOL, {"reference": "EMP-1"}), None),
    (ToolCall("id", EMPLOYEE_TOOL, {"reference_kind": "id", "reference": "EMP-1", "cypher": "MATCH"}), None),
    (_retrieval_call(reference=123), None),
    (_retrieval_call(reference="\ud800"), None),
    (_retrieval_call(reference=""), tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "id", "")),
    (_retrieval_call(reference="🧭" * 1921), tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "id", "🧭" * 1921)),
    (_retrieval_call(kind="full_name", reference="\x1c"),
     tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "full_name", "\x1c")),
    (_retrieval_call(kind="partial_name", reference="Ad"), None),
    (_retrieval_call(), tools.TargetIntent(EMPLOYEE_TOOL, "Project", "id", "EMP-1")),
    (_retrieval_call(), tools.TargetIntent("get_employee_projects", "Employee", "id", "EMP-1")),
    (_retrieval_call(), tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "id", "EMP-2")),
    (_retrieval_call(), None),
    (_retrieval_call("get_department_organization", "full_name", "Operations"),
     tools.TargetIntent("get_department_organization", "Department", "full_name", "Operations")),
])
def test_invalid_or_unintended_calls_open_no_database_transaction(tool_call, intent):
    session = Mock()
    with pytest.raises(tools.ToolValidationError):
        tools.dispatch_retrieval(session, tool_call, intent=intent, evidence=EvidenceLedger())
    session.execute_read.assert_not_called()


@pytest.mark.parametrize("status", [
    rm.EntityResolutionStatus.NOT_FOUND, rm.EntityResolutionStatus.AMBIGUOUS,
    rm.EntityResolutionStatus.INDETERMINATE, rm.EntityResolutionStatus.SEARCH_LIMIT,
])
def test_unresolved_identities_cannot_dispatch(monkeypatch, status):
    result = rm.EntityResolutionResult(status, (_candidate("Employee", "EMP-1"),))
    monkeypatch.setattr(tools.retrieval, "resolve_entity", Mock(return_value=result))
    operation = _stub_operation(monkeypatch, EMPLOYEE_TOOL, None)
    intent = tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "full_name", "Ada Ng")
    assert tools.dispatch_retrieval(
        Mock(), _retrieval_call(kind="full_name", reference="Ada Ng"), intent=intent, evidence=EvidenceLedger(),
    ) is result
    operation.assert_not_called()


def test_trusted_complete_name_uses_existing_normalization(monkeypatch):
    tx = Mock()
    tx.run.return_value = iter([{
        "node": {
            "id": "EMP-1", "labels_ok": True, "first_name": "Ada", "last_name": "Ng", "job_title": "Engineer",
            "name_overflow": False, "title_overflow": False,
        },
    }])
    session = Mock()
    session.execute_read.side_effect = lambda callback: callback(tx)
    operation = _stub_operation(monkeypatch, EMPLOYEE_TOOL, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    name = "  ADA\u00a0ng  "
    intent = tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "full_name", name)
    result = tools.dispatch_retrieval(
        session, _retrieval_call(kind="full_name", reference=name), intent=intent, evidence=EvidenceLedger(),
    )
    assert result.lookup == FOUND
    operation.assert_called_once_with(session, "EMP-1")


def test_suggestion_requires_explicit_selection_and_exact_id_recheck(monkeypatch):
    candidate = _candidate("Employee", "EMP-1", rm.EntityMatchBasis.TOKEN_PREFIX)
    suggestions = rm.EntitySuggestionsResult(rm.EntitySuggestionsStatus.SUGGESTIONS, (candidate,))
    suggester = Mock(return_value=suggestions)
    monkeypatch.setattr(tools.retrieval, "suggest_entities", suggester)
    session = Mock()
    assert tools.suggest_targets(session, "Employee", "Ad") is suggestions
    suggester.assert_called_once_with(session, "Employee", "Ad")
    operation = _stub_operation(monkeypatch, EMPLOYEE_TOOL, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    with pytest.raises(tools.ToolValidationError):
        tools.dispatch_retrieval(session, _retrieval_call(), intent=None, evidence=EvidenceLedger())
    with pytest.raises(tools.ToolValidationError):
        tools.confirm_choice(EMPLOYEE_TOOL, suggestions, rm.EntityIdentity("Employee", "EMP-2"))
    operation.assert_not_called()

    intent = tools.confirm_choice(EMPLOYEE_TOOL, suggestions, candidate.identity)
    resolver = Mock(return_value=rm.EntityResolutionResult(rm.EntityResolutionStatus.FOUND, (candidate,)))
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)
    assert tools.dispatch_retrieval(session, _retrieval_call(), intent=intent, evidence=EvidenceLedger()).lookup == FOUND
    resolver.assert_called_once_with(session, "Employee", "EMP-1", match_by="id")
    operation.assert_called_once_with(session, "EMP-1")


def test_database_failure_propagates_sanitized_error_without_a_result(monkeypatch):
    resolver = Mock(side_effect=RetrievalError("Entity resolution failed (database)"))
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)
    operation = _stub_operation(monkeypatch, EMPLOYEE_TOOL, None)
    intent = tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "id", "EMP-1")
    with pytest.raises(RetrievalError, match=r"Entity resolution failed \(database\)"):
        tools.dispatch_retrieval(Mock(), _retrieval_call(), evidence=EvidenceLedger(), intent=intent)
    operation.assert_not_called()


def _stage(ledger, result, identifier="call-1"):
    return ledger.stage_result(ToolCall(identifier, "get_employee_projects", {}), prepare_evidence(result))


def _deliver(ledger, result, identifier="call-1"):
    staged = _stage(ledger, result, identifier)
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    return staged.result.payload["records"][0]


def test_entity_reference_needs_delivery_matching_type_and_independent_intent(monkeypatch):
    ledger = EvidenceLedger()
    staged = _stage(ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    row = staged.result.payload["records"][0]
    reference = row["fact"]["identity"]["entity_ref"]
    intent = tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "entity_ref", reference)
    request = _retrieval_call(kind="entity_ref", reference=reference)
    session = Mock()
    with pytest.raises(tools.ToolValidationError):
        tools.dispatch_retrieval(session, request, intent=intent, evidence=ledger)
    ledger.mark_submitted(staged)
    with pytest.raises(tools.ToolValidationError):
        tools.dispatch_retrieval(session, request, intent=intent, evidence=ledger)
    ledger.mark_delivered(staged)
    for rejected_call, proposed, selected_ledger in (
        (request, None, ledger),
        (request, intent, EvidenceLedger()),
        (_retrieval_call("get_project_context", "entity_ref", reference),
         tools.TargetIntent("get_project_context", "Project", "entity_ref", reference), ledger),
        (_retrieval_call(kind="entity_ref", reference=row["evidence_ref"]),
         tools.TargetIntent(EMPLOYEE_TOOL, "Employee", "entity_ref", row["evidence_ref"]), ledger),
    ):
        with pytest.raises(tools.ToolValidationError):
            tools.dispatch_retrieval(session, rejected_call, intent=proposed, evidence=selected_ledger)
    session.execute_read.assert_not_called()

    found = rm.EntityResolutionResult(rm.EntityResolutionStatus.FOUND, (_candidate("Employee", "EMP-1"),))
    resolver = Mock(return_value=found)
    monkeypatch.setattr(tools.retrieval, "resolve_entity", resolver)
    operation = _stub_operation(monkeypatch, EMPLOYEE_TOOL, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    assert tools.dispatch_retrieval(session, request, intent=intent, evidence=ledger).lookup == FOUND
    resolver.assert_called_once_with(session, "Employee", "EMP-1", match_by="id")
    operation.assert_called_once_with(session, "EMP-1")


def _submission(status="answered", statements=(), excerpt_refs=()):
    return ToolCall("final", "submit_answer", {
        "status": status, "statements": list(statements), "excerpt_refs": list(excerpt_refs),
    })


def _statement(text, *refs):
    return {"text": text, "evidence_refs": list(refs)}


def test_one_closed_terminal_schema_and_statement_level_citation_reuse():
    schema = tools.SUBMIT_ANSWER_TOOL.parameters
    assert _portable_schema(schema)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"status", "statements", "excerpt_refs"}
    assert set(schema["properties"]["status"]["enum"]) == {
        "answered", "insufficient_evidence", "needs_clarification", "unsupported",
    }
    item_schema = schema["properties"]["statements"]["items"]
    assert item_schema["additionalProperties"] is False
    assert set(item_schema["required"]) == {"text", "evidence_refs"}
    ledger = EvidenceLedger()
    row = _deliver(ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    ref = row["evidence_ref"]
    claims = [_statement("Ada Ng is recorded.", ref), _statement("The job title is CEO.\x1b", ref)]
    validated = tools.validate_submission(
        _submission(statements=claims), ledger, context=tools.TerminalContext(tools.TerminalMode.NORMAL),
    )
    assert [statement.evidence_refs for statement in validated.statements] == [(ref,), (ref,)]
    assert tools.render_submission(validated) == f"- {ledger.excerpts((ref,))[0]}"


@pytest.mark.parametrize(("status", "mode", "clarifies", "unsupported", "valid"), [
    ("insufficient_evidence", tools.TerminalMode.NORMAL, False, False, True),
    ("insufficient_evidence", tools.TerminalMode.EXCERPTS, False, False, True),
    ("needs_clarification", tools.TerminalMode.NORMAL, True, False, True),
    ("needs_clarification", tools.TerminalMode.NORMAL, False, False, False),
    ("needs_clarification", tools.TerminalMode.EXCERPTS, True, False, False),
    ("unsupported", tools.TerminalMode.NORMAL, False, True, True),
    ("unsupported", tools.TerminalMode.NORMAL, False, False, False),
    ("unsupported", tools.TerminalMode.EXCERPTS, False, True, False),
    ("partial", tools.TerminalMode.EXCERPTS, False, False, False),
    ("answered", tools.TerminalMode.NORMAL, False, False, False),
    ("answered", tools.TerminalMode.EXCERPTS, False, False, False),
])
def test_terminal_non_answer_status_modes(status, mode, clarifies, unsupported, valid):
    context = tools.TerminalContext(mode, clarifies, unsupported)
    request = _submission(status)
    ledger = EvidenceLedger()
    if valid:
        result = tools.validate_submission(request, ledger, context=context)
        assert result.status == status
        assert tools.render_submission(result)
    else:
        with pytest.raises(tools.ToolValidationError):
            tools.validate_submission(request, ledger, context=context)


def test_excerpt_mode_renders_only_selected_evidence_and_rejects_prose():
    ledger = EvidenceLedger()
    row = _deliver(ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    other = _deliver(ledger, rm.ProjectContextResult(FOUND, PROJECT), "second")
    context = tools.TerminalContext(tools.TerminalMode.EXCERPTS)
    ref = row["evidence_ref"]
    submission = tools.validate_submission(_submission(excerpt_refs=[ref]), ledger, context=context)
    result = tools.render_submission(submission)
    assert result.startswith("Partial answer\n")
    assert f"[{ref}]" in result
    assert other["evidence_ref"] not in result
    assert "Platform" not in result
    for request in (
        _submission(statements=[_statement("Bypass", ref)], excerpt_refs=[ref]),
        _submission(excerpt_refs=[ref, ref]),
        _submission(excerpt_refs=["E.unknown.0001"]),
        _submission("insufficient_evidence", excerpt_refs=[ref]),
    ):
        with pytest.raises(tools.ToolValidationError):
            tools.validate_submission(request, ledger, context=context)


def test_invalid_answer_is_rejected_atomically():
    ledger = EvidenceLedger()
    row = _deliver(ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    other_ledger = EvidenceLedger()
    other = _deliver(other_ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))
    staged = _stage(ledger, rm.ProjectContextResult(FOUND, PROJECT), "second")
    undelivered = staged.result.payload["records"][0]["evidence_ref"]
    ref = row["evidence_ref"]
    context = tools.TerminalContext(tools.TerminalMode.NORMAL)
    for invalid in (
        _statement("bad", row["fact"]["identity"]["entity_ref"]),
        _statement("bad", other["evidence_ref"]),
        _statement("bad", undelivered),
        _statement("bad"),
        _statement("bad", ref, ref),
        _statement("  ", ref),
        _statement("\ud800", ref),
        {"text": "Claim", "evidence_refs": [ref], "extra": True},
    ):
        with pytest.raises(tools.ToolValidationError):
            tools.validate_submission(_submission(statements=[_statement("good", ref), invalid]), ledger, context=context)


@pytest.mark.parametrize(("relevant", "mode"), [
    (True, tools.TerminalMode.EXCERPTS),
    (None, tools.TerminalMode.EXCERPTS),
    (False, tools.TerminalMode.NORMAL),
])
def test_omission_relevance_selects_application_validation_mode(relevant, mode):
    ledger = EvidenceLedger()
    ref = _deliver(ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))["evidence_ref"]
    context = tools.TerminalContext.from_omission_relevance(relevant)
    assert context.mode == mode
    prose = _submission(statements=[_statement("Recorded engineer", ref)])
    excerpts = _submission(excerpt_refs=[ref])
    accepted, rejected = (prose, excerpts) if mode == tools.TerminalMode.NORMAL else (excerpts, prose)
    assert tools.validate_submission(accepted, ledger, context=context).status == tools.TerminalStatus.ANSWERED
    with pytest.raises(tools.ToolValidationError):
        tools.validate_submission(rejected, ledger, context=context)


def test_evidence_record_and_text_limits_do_not_cap_answer_statements():
    ledger = EvidenceLedger()
    ref = _deliver(ledger, rm.EmployeeSkillsResult(FOUND, EMPLOYEE))["evidence_ref"]
    claims = [_statement("A" * 257, ref), *(_statement(f"Item {i}", ref) for i in range(20))]
    result = tools.validate_submission(
        _submission(statements=claims), ledger, context=tools.TerminalContext(tools.TerminalMode.NORMAL),
    )
    assert len(result.statements) == 21
    assert len(result.statements[0].text.encode("utf-8")) == 257
