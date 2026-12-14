from dataclasses import replace
from datetime import date
import json

import pytest

from graphrag import qa_evidence as evidence
from graphrag import retrieval_models as rm
from graphrag.llm.contracts import ToolCall, snapshot_json_object

FOUND = rm.LookupStatus.FOUND
DAY = date(2026, 5, 1)
EMPLOYEE = rm.EmployeeSummary("EMP-1", "Ada", "Ng", "Engineer")
MANAGER = rm.EmployeeSummary("EMP-2", "Morgan", "Lee", "Director")
PROJECT = rm.ProjectSummary("PRJ-1", "Horizon", "active")
OTHER_PROJECT = rm.ProjectSummary("PRJ-2", "Platform", "cancelled")
DEPARTMENT = rm.DepartmentSummary("DEP-1", "Operations")
OFFICE = rm.OfficeSummary("OFF-1", "Central", "Stockholm", "Sweden")


def edge(source_label, source_id, kind, target_label, target_id):
    return rm.EdgeEvidence(rm.EntityIdentity(source_label, source_id), kind, rm.EntityIdentity(target_label, target_id))


WORKS_ON = edge("Employee", "EMP-1", "WORKS_ON", "Project", "PRJ-1")
REPORTS_TO = edge("Employee", "EMP-1", "REPORTS_TO", "Employee", "EMP-2")
OWNS = edge("Department", "DEP-1", "OWNS", "Project", "PRJ-1")
REQUIRES = edge("Project", "PRJ-1", "REQUIRES_SKILL", "Skill", "S-1")
HAS = edge("Employee", "EMP-1", "HAS_SKILL", "Skill", "S-1")
REQUIREMENT = rm.SkillRequirement("S-1", "SQL", "advanced", REQUIRES)
ISSUE = rm.DataIssue(rm.IssueCode.MALFORMED_PROPERTIES, 3)


def call(identifier="test"):
    return ToolCall(identifier, "get_employee_projects", {})


def encoded(payload):
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def stage(result, ledger=None, identifier="test"):
    if ledger is None:
        ledger = evidence.EvidenceLedger()
    return ledger.stage_result(call(identifier), evidence.prepare_evidence(result))


def deliver(ledger, staged):
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    return staged.result.payload


@pytest.mark.parametrize(("result", "directions"), [
    (rm.EmployeeProjectsResult(FOUND, EMPLOYEE, (rm.EmployeeProjectAssignment(
        PROJECT, "Engineer", 25, DAY, DAY, WORKS_ON),)), [WORKS_ON]),
    (rm.EmployeeSkillsResult(FOUND, EMPLOYEE, (rm.EmployeeSkill("S-1", "SQL", "Data", "expert", 3, HAS),)), [HAS]),
    (rm.EmployeeTechnologiesResult(FOUND, EMPLOYEE, (rm.EmployeeTechnology(
        "T-1", "Python", "Languages", 2, tech := edge("Employee", "EMP-1", "HAS_EXPERIENCE_WITH", "Technology", "T-1")
    ),)), [tech]),
    (rm.DirectReportsResult(FOUND, MANAGER, (rm.DirectReport(EMPLOYEE, REPORTS_TO),)), [REPORTS_TO]),
    (rm.ManagementChainResult(
        FOUND, EMPLOYEE, (rm.ManagementHop(MANAGER, REPORTS_TO),), rm.ChainTermination.CYCLE,
    ), [REPORTS_TO]),
    (rm.EmployeeOrganizationResult(
        FOUND, EMPLOYEE,
        rm.EmployeeDepartment(DEPARTMENT, works_in := edge("Employee", "EMP-1", "WORKS_IN", "Department", "DEP-1")),
        rm.EmployeeBaseOffice(OFFICE, based_at := edge("Employee", "EMP-1", "BASED_AT", "Office", "OFF-1")),
    ), [works_in, based_at]),
    (rm.DepartmentOrganizationResult(
        FOUND, DEPARTMENT,
        rm.DepartmentLeader(EMPLOYEE, leads := edge("Employee", "EMP-1", "LEADS", "Department", "DEP-1")),
        (rm.DepartmentMember(EMPLOYEE, works_in),),
        (rm.DepartmentOffice(OFFICE, located := edge("Department", "DEP-1", "LOCATED_AT", "Office", "OFF-1")),),
        (rm.DepartmentProject(PROJECT, OWNS),),
    ), [leads, works_in, located, OWNS]),
    (rm.ProjectStaffingResult(
        FOUND, PROJECT, rm.ProjectOwnership(DEPARTMENT, OWNS),
        rm.ProjectManagement(MANAGER, manages := edge("Employee", "EMP-2", "MANAGES", "Project", "PRJ-1")),
        (rm.ProjectAssignment(EMPLOYEE, "Engineer", 25, DAY, DAY, WORKS_ON),), (ISSUE,), True,
    ), [OWNS, manages, WORKS_ON]),
    (rm.ProjectDependenciesResult(
        FOUND, PROJECT,
        (rm.ProjectDependency(OTHER_PROJECT, prereq := edge("Project", "PRJ-1", "DEPENDS_ON", "Project", "PRJ-2")),),
        (rm.ProjectDependency(OTHER_PROJECT, dependent := edge("Project", "PRJ-2", "DEPENDS_ON", "Project", "PRJ-1")),),
        dependents_truncated=True,
    ), [prereq, dependent]),
    (rm.ProjectContextResult(
        FOUND, PROJECT, rm.ProjectDetails("Description", "high", DAY, DAY), rm.ProjectOwnership(DEPARTMENT, OWNS),
        (rm.ProjectClient("C-1", "Client", "Software", "Sweden",
                          client := edge("Project", "PRJ-1", "DELIVERED_FOR", "Client", "C-1")),),
        (rm.ProjectTechnology("T-1", "Python", "Languages",
                              uses := edge("Project", "PRJ-1", "USES_TECHNOLOGY", "Technology", "T-1")),),
        (REQUIREMENT,), (ISSUE,), technologies_truncated=True,
    ), [OWNS, client, uses, REQUIRES]),
    (rm.RecordedSkillCoverageResult(
        FOUND, PROJECT, rm.CoverageAssessment.ASSESSED, (REQUIREMENT,),
        (rm.SkillCoverageCandidate(EMPLOYEE, (rm.SkillCoverageEvidence(REQUIREMENT, "expert", HAS),)),),
        (ISSUE,), True,
    ), [REQUIRES, REQUIRES, HAS]),
])
def test_all_retrieval_projections_are_safe_and_preserve_semantics(result, directions):
    ledger = evidence.EvidenceLedger()
    staged = stage(result, ledger)
    payload = deliver(ledger, staged)
    assert snapshot_json_object(payload) == payload
    assert payload["lookup"] == "found"
    assert payload["records"][0]["collection"] == "anchor"
    assert payload["issues"] == [
        {"code": issue.code.value, "count": issue.count} for issue in getattr(result, "issues", ())
    ]
    assert not any(payload["application_truncated"].values())
    assert not {"email", "budget", "currency", "credential", "token"} & set(_keys(payload))
    edges = [value for row in payload["records"] for value in row["fact"].values()
             if isinstance(value, dict) and "relationship_type" in value]
    assert [(item["source"]["business_id"], item["relationship_type"], item["target"]["business_id"])
            for item in edges] == [(item.source.business_id, item.relationship_type, item.target.business_id)
                                   for item in directions]
    if isinstance(result, (rm.EmployeeProjectsResult, rm.ProjectStaffingResult)):
        assert payload["records"][-1]["fact"]["start_date"] == "2026-05-01"
    if isinstance(result, rm.ManagementChainResult):
        assert payload["termination"] == "cycle"
    if isinstance(result, rm.RecordedSkillCoverageResult):
        assert payload["assessment"] == "assessed"
        assert payload["source_truncated"] == {"requirements": False, "candidates": True}
    if isinstance(result, rm.ProjectContextResult):
        assert payload["source_truncated"] == {"clients": False, "technologies": True, "requirements": False}
        assert payload["records"][1]["fact"]["identity"]["business_id"] == PROJECT.project_id


def _keys(value):
    if isinstance(value, dict):
        yield from value
        for child in value.values():
            yield from _keys(child)
    if isinstance(value, list):
        for child in value:
            yield from _keys(child)


@pytest.mark.parametrize("shortfall", [0, 1])
def test_scoped_delivery_uses_remaining_question_budget_and_only_registers_selected_facts(shortfall):
    client = rm.ProjectClient(
        "C-1", "Client", "Software", "Sweden", edge("Project", "PRJ-1", "DELIVERED_FOR", "Client", "C-1"),
    )
    result = rm.ProjectContextResult(
        FOUND, PROJECT, clients=(client,), requirements=(REQUIREMENT,), clients_truncated=True,
        issues=(ISSUE, rm.DataIssue(rm.IssueCode.MISSING_TECHNOLOGIES_USED, 1)),
        rejected_collections=frozenset({"clients"}),
    )
    prepared = evidence.prepare_evidence(result)
    selection = frozenset({"requirements"})
    baseline = evidence.EvidenceLedger().stage_result(call(), prepared, collections=selection)
    ledger = evidence.EvidenceLedger(spent_bytes=evidence.MAX_QUESTION_BYTES - baseline.size + shortfall)
    staged = ledger.stage_result(call(), prepared, collections=selection)
    payload = staged.result.payload
    expected = ["anchor"] if shortfall else ["anchor", "requirements"]
    assert [row["collection"] for row in payload["records"]] == expected
    assert payload["source_truncated"] == {"requirements": False}
    assert payload["application_truncated"] == {"anchor": False, "requirements": bool(shortfall)}
    assert payload["issues"] == [{"code": str(ISSUE.code), "count": ISSUE.count}]
    assert not staged.diagnostic_omissions and not staged.empty_collections
    ledger.mark_submitted(staged)
    ledger.mark_delivered(staged)
    identities = {ledger.resolve_entity_ref(ref) for ref in staged.entity_references}
    assert identities == ({REQUIRES.source} if shortfall else {REQUIRES.source, REQUIRES.target})
    assert not ledger.has_citation(payload["records"][0]["evidence_ref"][:-4] + "0003")
    assert ledger.remaining_bytes >= 0


def test_record_limit_and_round_robin_with_independent_source_flags(monkeypatch):
    monkeypatch.setattr(evidence, "MAX_TOOL_BYTES", 40_000)
    dependency = rm.ProjectDependency(OTHER_PROJECT, edge("Project", "PRJ-1", "DEPENDS_ON", "Project", "PRJ-2"))
    dependent = rm.ProjectDependency(OTHER_PROJECT, edge("Project", "PRJ-2", "DEPENDS_ON", "Project", "PRJ-1"))
    result = rm.ProjectDependenciesResult(FOUND, PROJECT, (dependency,) * 10, (dependent,) * 9,
                                          dependents_truncated=True)
    exact = evidence.prepare_evidence(result).payload
    assert len(exact["records"]) == 20
    assert not any(exact["application_truncated"].values())
    overflow = evidence.prepare_evidence(replace(result, dependents=(dependent,) * 10)).payload
    assert [row["collection"] for row in overflow["records"]] == ["anchor"] + [
        "prerequisites", "dependents",
    ] * 9 + ["prerequisites"]
    assert overflow["source_truncated"] == {"prerequisites": False, "dependents": True}
    assert overflow["application_truncated"] == {"anchor": False, "prerequisites": False, "dependents": True}


def _assignments_with_size(monkeypatch, size):
    assignment = rm.EmployeeProjectAssignment(PROJECT, "r", 25, DAY, DAY, WORKS_ON)
    with monkeypatch.context() as patch:
        patch.setattr(evidence, "MAX_TOOL_BYTES", 10_000)
        patch.setattr(evidence, "MAX_QUESTION_BYTES", 10_000)
        for count in range(1, 20):
            base = rm.EmployeeProjectsResult(FOUND, EMPLOYEE, (assignment,) * count)
            extra = size - stage(base).size
            if 0 <= extra <= count * 255:
                roles = ["r" * (1 + min(255, max(0, extra - index * 255))) for index in range(count)]
                return replace(base, assignments=tuple(replace(assignment, role=role) for role in roles))
    pytest.fail("Could not construct an envelope for the requested byte boundary.")


def test_exact_per_tool_bytes_and_one_byte_overflow(monkeypatch):
    exact = _assignments_with_size(monkeypatch, 4096)
    overflow = _assignments_with_size(monkeypatch, 4097)
    staged = stage(exact)
    assert staged.size == len(encoded(staged.result.payload)) == 4096
    assert not staged.result.payload["application_truncated"]["assignments"]
    shortened = stage(overflow)
    assert shortened.size < 4096
    assert shortened.result.payload["application_truncated"]["assignments"]
    assert shortened.omitted_collections == {"assignments"}


@pytest.mark.parametrize("remaining", [0, 1, 64])
def test_cumulative_byte_boundary_and_compact_status(monkeypatch, remaining):
    ledger = evidence.EvidenceLedger()
    full = _assignments_with_size(monkeypatch, 4096)
    last = _assignments_with_size(monkeypatch, 4096 - remaining)
    for identifier, result in (("first", full), ("second", full), ("third", last)):
        deliver(ledger, stage(result, ledger, identifier))
    assert ledger.remaining_bytes == remaining

    limit = stage(rm.EmployeeProjectsResult(FOUND, EMPLOYEE, issues=(ISSUE,)), ledger, "fourth")
    assert isinstance(limit, evidence.EvidenceLimit)
    assert limit.prepared.payload["issues"] == [{"code": "malformed_properties", "count": 3}]
    assert limit.reason == evidence.BUDGET_EXHAUSTED
    if remaining < 64:
        assert limit.status_result is None
    else:
        assert deliver(ledger, limit.status_result) == {"status": evidence.BUDGET_EXHAUSTED}
        assert ledger.remaining_bytes == 64 - limit.status_result.size


def test_cumulative_selection_preserves_a_metadata_only_result(monkeypatch):
    ledger = evidence.EvidenceLedger()
    full = _assignments_with_size(monkeypatch, 4096)
    short = _assignments_with_size(monkeypatch, 4096 - 250)
    for identifier, result in (("first", full), ("second", full), ("third", short)):
        deliver(ledger, stage(result, ledger, identifier))
    staged = stage(rm.EmployeeProjectsResult(FOUND, EMPLOYEE, issues=(ISSUE,)), ledger, "fourth")
    payload = staged.result.payload
    assert payload["records"] == []
    assert payload["application_truncated"]["anchor"]
    assert payload["issues"] == [{"code": "malformed_properties", "count": 3}]


@pytest.mark.parametrize("result, identity, empty", [
    (rm.EmployeeProjectsResult(FOUND, EMPLOYEE), ("Employee", "EMP-1"), ("assignments",)),
    (rm.EmployeeSkillsResult(FOUND, EMPLOYEE, truncated=True), ("Employee", "EMP-1"), ()),
    (rm.EmployeeSkillsResult(FOUND, EMPLOYEE, issues=(ISSUE,)), ("Employee", "EMP-1"), ()),
    (rm.RecordedSkillCoverageResult(
        FOUND, PROJECT, rm.CoverageAssessment.INDETERMINATE,
        issues=(rm.DataIssue(rm.IssueCode.MISSING_REQUIREMENTS, 1),),
    ),
     ("Project", "PRJ-1"), ()),
    (rm.RecordedSkillCoverageResult(FOUND, PROJECT, rm.CoverageAssessment.ASSESSED, (REQUIREMENT,)),
     ("Project", "PRJ-1"), ("candidates",)),
])
def test_delivered_evidence_exposes_only_confirmed_empty_collections(result, identity, empty):
    ledger = evidence.EvidenceLedger()
    staged = stage(result, ledger)
    anchor = rm.EntityIdentity(*identity)
    ledger.mark_submitted(staged)
    assert ledger.delivered_evidence(staged.call_id, anchor=anchor) is None
    ledger.mark_delivered(staged)
    delivered = ledger.delivered_evidence(staged.call_id, anchor=anchor)
    assert delivered.anchor_ref == delivered.citations[0]
    assert delivered.empty_collections == empty
    wrong_anchor = ledger.delivered_evidence(staged.call_id, anchor=rm.EntityIdentity(anchor.label, "OTHER"))
    assert wrong_anchor.anchor_ref is None
    assert wrong_anchor.display_name is None
    assert wrong_anchor.empty_collections == ()


def test_assignment_dropped_by_payload_budget_is_not_empty(monkeypatch):
    ledger = evidence.EvidenceLedger()
    empty = stage(rm.EmployeeProjectsResult(FOUND, EMPLOYEE))
    result = rm.EmployeeProjectsResult(FOUND, EMPLOYEE, (
        rm.EmployeeProjectAssignment(PROJECT, "Engineer", 25, DAY, DAY, WORKS_ON),
    ))
    prepared = evidence.prepare_evidence(result)
    monkeypatch.setattr(evidence, "MAX_TOOL_BYTES", empty.size)
    staged = ledger.stage_result(call(), prepared)
    payload = deliver(ledger, staged)
    assert [row["collection"] for row in payload["records"]] == ["anchor"]
    assert payload["application_truncated"]["assignments"]
    anchor = rm.EntityIdentity("Employee", "EMP-1")
    assert ledger.delivered_evidence(staged.call_id, anchor=anchor).empty_collections == ()


def test_cumulative_selection_recovers_small_assignment_outside_prepared_view(monkeypatch):
    ledger = evidence.EvidenceLedger()
    full = _assignments_with_size(monkeypatch, 4096)
    last = _assignments_with_size(monkeypatch, 3096)
    for identifier, result in (("first", full), ("second", full), ("third", last)):
        deliver(ledger, stage(result, ledger, identifier))
    assert ledger.remaining_bytes == 1000

    large = tuple(
        rm.EmployeeProjectAssignment(
            replace(PROJECT, project_id=f"PRJ-{ordinal}", name="x" * 256), "y" * 82, 25, DAY, DAY,
            edge("Employee", "EMP-1", "WORKS_ON", "Project", f"PRJ-{ordinal}"),
        )
        for ordinal in range(10, 14)
    )
    small = rm.EmployeeProjectAssignment(PROJECT, "role", 25, DAY, DAY, WORKS_ON)
    prepared = evidence.prepare_evidence(rm.EmployeeProjectsResult(FOUND, EMPLOYEE, (*large, small)))
    assert [row["fact"]["role"] for row in prepared.payload["records"][1:]] == ["y" * 82] * 4
    assert prepared.payload["application_truncated"]["assignments"]

    staged = ledger.stage_result(call("fourth"), prepared)
    payload = staged.result.payload
    assert staged.size == len(encoded(payload)) == 879
    assert [row["collection"] for row in payload["records"]] == ["anchor", "assignments"]
    assert payload["records"][1]["fact"]["role"] == "role"
    assert payload["application_truncated"] == {"anchor": False, "assignments": True}
    reference = payload["records"][1]["evidence_ref"]
    assert not ledger.has_citation(reference)
    ledger.mark_submitted(staged)
    assert not ledger.has_citation(reference)
    ledger.mark_delivered(staged)
    assert ledger.has_citation(reference)
    assert ledger.remaining_bytes == 121


def test_staging_recomputes_collection_truncation_from_its_selected_records(monkeypatch):
    long_id = "x" * 256
    prerequisite = rm.ProjectDependency(
        replace(OTHER_PROJECT, project_id=long_id, name="y" * 256),
        edge("Project", PROJECT.project_id, "DEPENDS_ON", "Project", long_id),
    )
    dependent = rm.ProjectDependency(
        OTHER_PROJECT, edge("Project", OTHER_PROJECT.project_id, "DEPENDS_ON", "Project", PROJECT.project_id),
    )
    result = rm.ProjectDependenciesResult(
        FOUND, PROJECT, (prerequisite,), (dependent,), dependents_truncated=True,
    )
    prepared_limit = stage(replace(result, dependents=())).size
    delivery_limit = stage(replace(result, prerequisites=())).size
    monkeypatch.setattr(evidence, "MAX_TOOL_BYTES", prepared_limit)
    monkeypatch.setattr(evidence, "MAX_QUESTION_BYTES", delivery_limit)

    prepared = evidence.prepare_evidence(result)
    assert [row["collection"] for row in prepared.payload["records"]] == ["anchor", "prerequisites"]
    assert prepared.payload["application_truncated"]["dependents"]
    staged = evidence.EvidenceLedger().stage_result(call(), prepared)
    payload = staged.result.payload
    assert [row["collection"] for row in payload["records"]] == ["anchor", "dependents"]
    assert payload["application_truncated"] == {"anchor": False, "prerequisites": True, "dependents": False}
    assert payload["source_truncated"] == {"prerequisites": False, "dependents": True}


def test_mandatory_metadata_cannot_be_dropped(monkeypatch):
    monkeypatch.setattr(evidence, "MAX_TOOL_BYTES", 16)
    with pytest.raises(evidence.EvidenceProjectionError, match="Mandatory"):
        evidence.prepare_evidence(rm.EmployeeProjectsResult(FOUND, EMPLOYEE, issues=(ISSUE,)))


@pytest.mark.parametrize(("value", "expected"), [
    ("x" * 255, "x" * 255),
    ("x" * 252 + "🧭", "x" * 252 + "🧭"),
    ("x" * 253 + "🧭", "x" * 253),
    ('"\\\u0001🧭' * 40, None),
])
def test_text_cap_and_serialized_escaping(value, expected):
    result = rm.EmployeeProjectsResult(FOUND, replace(EMPLOYEE, first_name=value))
    staged = stage(result)
    row = staged.result.payload["records"][0]
    text = row["fact"]["first_name"]
    assert len(text.encode("utf-8")) <= 256
    assert value.startswith(text)
    if expected is not None:
        assert text == expected
    assert row["text_clipped"] == (text != value)
    assert staged.size == len(encoded(staged.result.payload))
    assert staged.omitted_collections == ({"anchor"} if text != value else set())


def test_id_is_never_clipped_and_chain_remains_a_prefix():
    long_id = "x" * 257
    hops = (
        rm.ManagementHop(MANAGER, REPORTS_TO),
        rm.ManagementHop(replace(MANAGER, employee_id=long_id),
                         edge("Employee", "EMP-2", "REPORTS_TO", "Employee", long_id)),
        rm.ManagementHop(
            replace(MANAGER, employee_id="EMP-3"),
            edge("Employee", long_id, "REPORTS_TO", "Employee", "EMP-3"),
        ),
    )
    payload = stage(rm.ManagementChainResult(FOUND, EMPLOYEE, hops, rm.ChainTermination.REACHED_CEO)).result.payload
    assert [item["collection"] for item in payload["records"]] == ["anchor", "hops"]
    assert payload["application_truncated"]["hops"]
    assert payload["termination"] == "reached_ceo"
    assert long_id not in repr(payload)
    exact = "🧭" * 64
    anchor = stage(rm.EmployeeProjectsResult(FOUND, replace(EMPLOYEE, employee_id=exact))).result.payload
    assert anchor["records"][0]["fact"]["identity"]["business_id"] == exact


def test_oversized_independent_record_can_be_skipped_for_next_fact():
    long_id = "p" * 257
    bad = rm.EmployeeProjectAssignment(
        replace(PROJECT, project_id=long_id),
        "Lead", 10, DAY, DAY,
        edge("Employee", "EMP-1", "WORKS_ON", "Project", long_id),
    )
    good = replace(
        bad, project=PROJECT, role="Engineer", evidence=WORKS_ON,
    )
    payload = stage(rm.EmployeeProjectsResult(FOUND, EMPLOYEE, (bad, good))).result.payload
    assert [row["fact"]["role"] for row in payload["records"] if row["collection"] == "assignments"] == ["Engineer"]
    assert payload["application_truncated"]["assignments"]


def test_skill_coverage_keeps_atomic_proofs_and_assessment_with_fifty_requirements():
    requirements = tuple(
        rm.SkillRequirement(f"S-{i}", f"Skill {i}", "advanced",
                            edge("Project", "PRJ-1", "REQUIRES_SKILL", "Skill", f"S-{i}"))
        for i in range(50)
    )
    proofs = tuple(rm.SkillCoverageEvidence(
        requirement, "expert", edge("Employee", "EMP-1", "HAS_SKILL", "Skill", requirement.skill_id),
    ) for requirement in requirements)
    result = rm.RecordedSkillCoverageResult(FOUND, PROJECT, rm.CoverageAssessment.ASSESSED, requirements,
                                            (rm.SkillCoverageCandidate(EMPLOYEE, proofs),))
    payload = stage(result).result.payload
    assert payload["assessment"] == "assessed"
    assert payload["application_truncated"]["candidates"]
    assert payload["application_truncated"]["requirements"]
    assert [row["collection"] for row in payload["records"][:5]] == [
        "anchor", "requirements", "candidates", "requirements", "candidates",
    ]
    for row in (item for item in payload["records"] if item["collection"] == "candidates"):
        fact = row["fact"]
        assert fact["requirement_edge"]["target"] == fact["recorded_edge"]["target"]
        assert fact["required_proficiency"] == "advanced"
        assert fact["recorded_proficiency"] == "expert"


def test_rejected_collection_metadata_survives_staging_without_changing_provider_payload(monkeypatch):
    monkeypatch.setattr(evidence, "token_urlsafe", lambda _: "a" * 22)
    result = rm.ProjectContextResult(
        FOUND, PROJECT, rm.ProjectDetails("Description", "high", DAY, DAY),
        requirements=(REQUIREMENT,), issues=(ISSUE,), technologies_truncated=True,
    )
    client_rejection = replace(result, rejected_collections=frozenset({"clients"}))
    requirements_rejection = replace(result, rejected_collections=frozenset({"requirements"}))
    client_ledger, requirements_ledger = evidence.EvidenceLedger(), evidence.EvidenceLedger()
    client_stage = stage(client_rejection, client_ledger)
    requirements_stage = stage(requirements_rejection, requirements_ledger)
    assert client_stage.result == requirements_stage.result
    assert client_stage.size == requirements_stage.size
    assert client_stage.diagnostic_omissions == {"clients"}
    assert requirements_stage.diagnostic_omissions == {"requirements"}
    assert client_stage.omitted_collections == {"clients", "technologies"}
    assert requirements_stage.omitted_collections == {"requirements", "technologies"}
    assert any(row["collection"] == "requirements" for row in client_stage.result.payload["records"])
    assert not any(row["collection"] == "clients" for row in client_stage.result.payload["records"])
    ref = client_stage.result.payload["records"][0]["evidence_ref"]
    client_ledger.mark_submitted(client_stage)
    assert not client_ledger.has_citation(ref)
    client_ledger.mark_delivered(client_stage)
    deliver(requirements_ledger, requirements_stage)
    assert client_ledger.has_citation(ref) and requirements_ledger.has_citation(ref)
    assert client_ledger.remaining_bytes == requirements_ledger.remaining_bytes == 12288 - client_stage.size


@pytest.mark.parametrize(("result_type", "anchor", "collection"), [
    (rm.ProjectStaffingResult, PROJECT, "owner"),
    (rm.EmployeeProjectsResult, EMPLOYEE, "assignments"),
    (rm.EmployeeSkillsResult, EMPLOYEE, "skills"),
    (rm.EmployeeTechnologiesResult, EMPLOYEE, "technologies"),
    (rm.ManagementChainResult, EMPLOYEE, "hops"),
    (rm.DirectReportsResult, MANAGER, "reports"),
    (rm.EmployeeOrganizationResult, EMPLOYEE, "department"),
    (rm.DepartmentOrganizationResult, DEPARTMENT, "offices"),
    (rm.ProjectDependenciesResult, PROJECT, "dependents"),
    (rm.ProjectContextResult, PROJECT, "clients"),
    (rm.RecordedSkillCoverageResult, PROJECT, "candidates"),
])
def test_result_construction_and_replace_snapshot_rejected_collections(
    result_type, anchor, collection,
):
    supplied = {collection}
    if result_type is rm.RecordedSkillCoverageResult:
        original = result_type(
            FOUND,
            anchor,
            assessment=rm.CoverageAssessment.ASSESSED,
            requirements=(REQUIREMENT,),
            rejected_collections=supplied,
        )
    elif result_type is rm.ManagementChainResult:
        original = result_type(
            FOUND,
            anchor,
            termination=rm.ChainTermination.MALFORMED_MANAGER,
            rejected_collections=supplied,
        )
    else:
        original = result_type(
            FOUND, anchor, rejected_collections=supplied,
        )
    supplied.add("caller mutation")
    assert original.rejected_collections == frozenset({collection})
    assert isinstance(original.rejected_collections, frozenset)

    replacement = {collection}
    updated = replace(original, rejected_collections=replacement)
    original_stage = stage(original)
    updated_stage = stage(updated)
    supplied.clear()
    replacement.clear()
    assert updated.rejected_collections == frozenset({collection})
    assert isinstance(updated.rejected_collections, frozenset)
    assert original_stage.diagnostic_omissions == updated_stage.diagnostic_omissions == frozenset({collection})
    assert original_stage.omitted_collections == updated_stage.omitted_collections == {collection}


def test_aggregate_issues_do_not_supply_missing_attribution():
    result = rm.EmployeeSkillsResult(FOUND, EMPLOYEE, issues=(ISSUE,))
    staged = stage(result)
    assert staged.result.payload["issues"] == [{"code": "malformed_properties", "count": 3}]
    assert not staged.omitted_collections


@pytest.mark.parametrize(("termination", "rejected", "expected"), [
    (rm.ChainTermination.REACHED_CEO, frozenset(), set()),
    (rm.ChainTermination.MISSING_MANAGER, frozenset(), {"hops"}),
    (rm.ChainTermination.CYCLE, frozenset(), {"hops"}),
    (rm.ChainTermination.CEO_HAS_MANAGER, frozenset(), {"hops"}),
    (rm.ChainTermination.DEPTH_LIMIT, frozenset(), {"hops"}),
    (rm.ChainTermination.MALFORMED_MANAGER, frozenset({"hops"}), {"hops"}),
])
def test_reporting_chain_combines_rejection_termination_and_limit_signals(termination, rejected, expected):
    result = rm.ManagementChainResult(FOUND, EMPLOYEE, termination=termination, rejected_collections=rejected)
    assert stage(result).omitted_collections == expected


@pytest.mark.parametrize(("assessment", "rejected", "expected"), [
    (rm.CoverageAssessment.INDETERMINATE, frozenset(), {"requirements", "candidates"}),
    (rm.CoverageAssessment.REQUIREMENT_LIMIT, frozenset(), {"requirements", "candidates"}),
    (rm.CoverageAssessment.ASSESSED, frozenset({"candidates"}), {"candidates"}),
    (rm.CoverageAssessment.ASSESSED, frozenset(), set()),
])
def test_coverage_combines_rejection_and_assessment_signals(
    assessment, rejected, expected,
):
    requirements = (
        (REQUIREMENT,)
        if assessment == rm.CoverageAssessment.ASSESSED
        else ()
    )
    result = rm.RecordedSkillCoverageResult(
        FOUND,
        PROJECT,
        assessment,
        requirements=requirements,
        rejected_collections=rejected,
    )
    assert stage(result).omitted_collections == expected


def test_references_require_confirmed_delivery_and_are_never_reused_across_questions():
    ledger = evidence.EvidenceLedger()
    other = evidence.EvidenceLedger()
    result = rm.EmployeeProjectsResult(FOUND, EMPLOYEE)
    prepared = evidence.prepare_evidence(result)
    staged = ledger.stage_result(call(), prepared)
    row = staged.result.payload["records"][0]
    ref, entity_ref = row["evidence_ref"], row["fact"]["identity"]["entity_ref"]
    assert not ledger.has_citation(prepared.payload["records"][0]["evidence_ref"])
    assert not ledger.has_citation(ref)
    assert ledger.resolve_entity_ref(entity_ref) is None
    with pytest.raises(evidence.EvidenceProjectionError):
        ledger.mark_delivered(staged)
    ledger.mark_submitted(staged)
    ledger.mark_submitted(staged)
    assert ledger.remaining_bytes == 12288 - staged.size
    assert not ledger.has_citation(ref)
    with pytest.raises(evidence.EvidenceProjectionError):
        other.mark_delivered(staged)
    ledger.mark_delivered(staged)
    ledger.mark_delivered(staged)
    assert ledger.has_citation(ref)
    assert ledger.resolve_entity_ref(entity_ref) == rm.EntityIdentity("Employee", "EMP-1")
    assert ledger.resolve_entity_ref(ref) is None
    assert not ledger.has_citation(entity_ref)
    other_row = deliver(other, stage(result, other))["records"][0]
    assert other_row["evidence_ref"].endswith(".0001") and ref.endswith(".0001")
    assert not other.has_citation(ref)
    assert other.resolve_entity_ref(entity_ref) is None
    assert not ledger.has_citation(other_row["evidence_ref"])

    second = deliver(ledger, stage(result, ledger, "second"))["records"][0]
    assert second["fact"]["identity"]["entity_ref"] == entity_ref
    assert second["evidence_ref"] != ref


def test_excerpt_order_and_caveats_are_deterministic():
    ledger = evidence.EvidenceLedger()
    result = rm.ManagementChainResult(
        FOUND, replace(EMPLOYEE, first_name="Ada\x1b"), (rm.ManagementHop(MANAGER, REPORTS_TO),),
        rm.ChainTermination.DEPTH_LIMIT,
    )
    rows = deliver(ledger, stage(result, ledger))["records"]
    first, second = (row["evidence_ref"] for row in rows)
    excerpts = ledger.excerpts((second, first))
    assert excerpts == ledger.excerpts((first, second))
    assert excerpts[0].startswith(f"[{first}] anchor")
    assert "Ada\\u001b" in excerpts[0]
    assert "Employee EMP-1 —REPORTS_TO→ Employee EMP-2" in excerpts[1]
    assert "source termination: depth_limit" in excerpts[1]
    assert "source omissions: hops" in excerpts[1]


def test_prepare_evidence_rejects_semantic_conflict_before_projection(
    monkeypatch,
):
    conflicting_edge = replace(
        HAS,
        source=rm.EntityIdentity("Employee", MANAGER.employee_id),
    )
    skill = rm.EmployeeSkill(
        "S-1", "SQL", "Data", "expert", 3, conflicting_edge,
    )
    result = rm.EmployeeSkillsResult(FOUND, EMPLOYEE, (skill,))

    def unexpected_layout(*args, **kwargs):
        pytest.fail("Semantic validation must precede evidence projection.")

    monkeypatch.setattr(evidence, "_layout", unexpected_layout)

    with pytest.raises(
        evidence.EvidenceProjectionError,
        match="Retrieval result contains inconsistent semantic evidence.",
    ):
        evidence.prepare_evidence(result)
