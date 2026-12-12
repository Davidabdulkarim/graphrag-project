from dataclasses import replace
from datetime import date

import pytest

from graphrag import retrieval_models as rm
from graphrag import retrieval_validation as validation


FOUND = rm.LookupStatus.FOUND
DAY = date(2026, 5, 1)
EMPLOYEE = rm.EmployeeSummary("EMP-1", "Ada", "Ng", "Engineer")
PROJECT = rm.ProjectSummary("PRJ-1", "Horizon", "active")
SOURCE = rm.EntityIdentity("Employee", "EMP-1")


CASES = [
    (
        validation._validate_employee_projects,
        rm.EmployeeProjectsResult,
        "assignments",
        rm.EmployeeProjectAssignment(
            PROJECT, "Engineer", 25, DAY, DAY,
            rm.EdgeEvidence(
                SOURCE, "WORKS_ON",
                rm.EntityIdentity("Project", "PRJ-1"),
            ),
        ),
    ),
    (
        validation._validate_employee_skills,
        rm.EmployeeSkillsResult,
        "skills",
        rm.EmployeeSkill(
            "S-1", "SQL", "Data", "expert", 3,
            rm.EdgeEvidence(
                SOURCE, "HAS_SKILL",
                rm.EntityIdentity("Skill", "S-1"),
            ),
        ),
    ),
    (
        validation._validate_employee_technologies,
        rm.EmployeeTechnologiesResult,
        "technologies",
        rm.EmployeeTechnology(
            "T-1", "Python", "Languages", 2,
            rm.EdgeEvidence(
                SOURCE, "HAS_EXPERIENCE_WITH",
                rm.EntityIdentity("Technology", "T-1"),
            ),
        ),
    ),
]


@pytest.mark.parametrize(
    "validate,result_type,collection,item", CASES,
    ids=["projects", "skills", "technologies"],
)
def test_accepts_consistent_employee_evidence(
    validate, result_type, collection, item,
):
    result = result_type(FOUND, EMPLOYEE, **{collection: (item,)})
    validate(result)


@pytest.mark.parametrize(
    "validate,result_type,collection,item", CASES,
    ids=["projects", "skills", "technologies"],
)
@pytest.mark.parametrize("conflict", [
    "source_id",
    "source_label",
    "target_id",
    "target_label",
    "relationship_type",
    "direction",
])
def test_rejects_conflicting_employee_evidence(
    validate, result_type, collection, item, conflict,
):
    edge = item.evidence

    if conflict == "source_id":
        edge = replace(edge, source=replace(edge.source, business_id="EMP-2"))
    elif conflict == "source_label":
        edge = replace(edge, source=replace(edge.source, label="Department"))
    elif conflict == "target_id":
        edge = replace(edge, target=replace(edge.target, business_id="OTHER-1"))
    elif conflict == "target_label":
        edge = replace(edge, target=replace(edge.target, label="Employee"))
    elif conflict == "relationship_type":
        edge = replace(edge, relationship_type="REPORTS_TO")
    elif conflict == "direction":
        edge = replace(edge, source=edge.target, target=edge.source)

    invalid_item = replace(item, evidence=edge)
    result = result_type(
        FOUND, EMPLOYEE, **{collection: (invalid_item,)},
    )

    with pytest.raises(validation.RetrievalSemanticError):
        validate(result)


@pytest.mark.parametrize(
    "validate,result_type,collection,item", CASES,
    ids=["projects", "skills", "technologies"],
)
def test_accepts_empty_employee_collection(
    validate, result_type, collection, item,
):
    validate(result_type(FOUND, EMPLOYEE))


@pytest.mark.parametrize(
    "validate,result_type,collection,item", CASES,
    ids=["projects", "skills", "technologies"],
)
def test_rejects_missing_employee_anchor(
    validate, result_type, collection, item,
):
    result = result_type(FOUND, None, **{collection: (item,)})

    with pytest.raises(validation.RetrievalSemanticError):
        validate(result)


MANAGER = rm.EmployeeSummary("EMP-2", "Morgan", "Lee", "Director")
CEO = rm.EmployeeSummary("EMP-3", "Grace", "Kim", "CEO")

MANAGER_ID = rm.EntityIdentity("Employee", "EMP-2")
CEO_ID = rm.EntityIdentity("Employee", "EMP-3")

FIRST_HOP = rm.ManagementHop(
    MANAGER,
    rm.EdgeEvidence(SOURCE, "REPORTS_TO", MANAGER_ID),
)

SECOND_HOP = rm.ManagementHop(
    CEO,
    rm.EdgeEvidence(MANAGER_ID, "REPORTS_TO", CEO_ID),
)

DIRECT_REPORT = rm.DirectReport(EMPLOYEE, FIRST_HOP.evidence)


@pytest.mark.parametrize("termination", list(rm.ChainTermination))
def test_accepts_consistent_management_chain(termination):
    result = rm.ManagementChainResult(
        FOUND, EMPLOYEE, (FIRST_HOP, SECOND_HOP), termination,
    )
    validation._validate_management_chain(result)


def test_accepts_empty_management_chain():
    result = rm.ManagementChainResult(
        FOUND, EMPLOYEE, (), rm.ChainTermination.MISSING_MANAGER,
    )
    validation._validate_management_chain(result)


@pytest.mark.parametrize("result", [
    rm.ManagementChainResult(
        FOUND, EMPLOYEE, (FIRST_HOP, SECOND_HOP), None,
    ),
    rm.ManagementChainResult(
        FOUND, EMPLOYEE, (FIRST_HOP, SECOND_HOP), "invalid",
    ),
    rm.ManagementChainResult(
        FOUND, EMPLOYEE, (FIRST_HOP, SECOND_HOP), "reached_ceo",
    ),
    rm.ManagementChainResult(
        rm.LookupStatus.NOT_FOUND,
        termination=rm.ChainTermination.REACHED_CEO,
    ),
], ids=[
    "missing-termination",
    "invalid-termination",
    "raw-string-termination",
    "not-found-with-termination",
])
def test_rejects_inconsistent_chain_termination(result):
    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(result)


@pytest.mark.parametrize("invalid_hop", [
    replace(
        SECOND_HOP,
        evidence=replace(SECOND_HOP.evidence, source=SOURCE),
    ),
    replace(
        SECOND_HOP,
        evidence=replace(SECOND_HOP.evidence, target=SOURCE),
    ),
    replace(
        SECOND_HOP,
        evidence=replace(
            SECOND_HOP.evidence, relationship_type="WORKS_ON",
        ),
    ),
    rm.ManagementHop(
        EMPLOYEE,
        rm.EdgeEvidence(MANAGER_ID, "REPORTS_TO", SOURCE),
    ),
    rm.ManagementHop(
        MANAGER,
        rm.EdgeEvidence(MANAGER_ID, "REPORTS_TO", MANAGER_ID),
    ),
], ids=[
    "discontinuous-source",
    "conflicting-target",
    "wrong-relationship",
    "cycle-to-anchor",
    "repeated-manager",
])
def test_rejects_conflicting_management_chain(invalid_hop):
    result = rm.ManagementChainResult(
        FOUND, EMPLOYEE, (FIRST_HOP, invalid_hop),
        rm.ChainTermination.MISSING_MANAGER,
    )
    with pytest.raises(validation.RetrievalSemanticError):
        validation._validate_management_chain(result)


def test_accepts_consistent_direct_reports():
    result = rm.DirectReportsResult(
        FOUND, MANAGER, (DIRECT_REPORT,),
    )
    validation._validate_direct_reports(result)


def test_accepts_empty_direct_reports():
    validation._validate_direct_reports(
        rm.DirectReportsResult(FOUND, MANAGER),
    )


@pytest.mark.parametrize("invalid_edge", [
    replace(FIRST_HOP.evidence, source=CEO_ID),
    replace(FIRST_HOP.evidence, target=CEO_ID),
    replace(FIRST_HOP.evidence, relationship_type="WORKS_ON"),
    rm.EdgeEvidence(MANAGER_ID, "REPORTS_TO", SOURCE),
], ids=[
    "wrong-employee",
    "wrong-manager",
    "wrong-relationship",
    "reversed-direction",
])
def test_rejects_conflicting_direct_reports(invalid_edge):
    result = rm.DirectReportsResult(
        FOUND, MANAGER,
        (replace(DIRECT_REPORT, evidence=invalid_edge),),
    )

    with pytest.raises(validation.RetrievalSemanticError):
        validation._validate_direct_reports(result)


@pytest.mark.parametrize("validate,result", [
    (
        validation._validate_management_chain,
        rm.ManagementChainResult(FOUND),
    ),
    (
        validation._validate_direct_reports,
        rm.DirectReportsResult(FOUND),
    ),
])
def test_rejects_missing_reporting_anchor(validate, result):
    with pytest.raises(validation.RetrievalSemanticError):
        validate(result)


DEPARTMENT = rm.DepartmentSummary("DEP-1", "Engineering")
OFFICE = rm.OfficeSummary("OFF-1", "Headquarters", "Stockholm", "Sweden")

DEPARTMENT_ID = rm.EntityIdentity("Department", "DEP-1")
OFFICE_ID = rm.EntityIdentity("Office", "OFF-1")
PROJECT_ID = rm.EntityIdentity("Project", "PRJ-1")

WORKS_IN = rm.EdgeEvidence(SOURCE, "WORKS_IN", DEPARTMENT_ID)
BASED_AT = rm.EdgeEvidence(SOURCE, "BASED_AT", OFFICE_ID)
LEADS = rm.EdgeEvidence(SOURCE, "LEADS", DEPARTMENT_ID)
LOCATED_AT = rm.EdgeEvidence(DEPARTMENT_ID, "LOCATED_AT", OFFICE_ID)
OWNS = rm.EdgeEvidence(DEPARTMENT_ID, "OWNS", PROJECT_ID)

EMPLOYEE_ORGANIZATION = rm.EmployeeOrganizationResult(
    FOUND,
    EMPLOYEE,
    rm.EmployeeDepartment(DEPARTMENT, WORKS_IN),
    rm.EmployeeBaseOffice(OFFICE, BASED_AT),
)

DEPARTMENT_ORGANIZATION = rm.DepartmentOrganizationResult(
    FOUND,
    DEPARTMENT,
    rm.DepartmentLeader(EMPLOYEE, LEADS),
    (rm.DepartmentMember(EMPLOYEE, WORKS_IN),),
    (rm.DepartmentOffice(OFFICE, LOCATED_AT),),
    (rm.DepartmentProject(PROJECT, OWNS),),
)


@pytest.mark.parametrize("validate,result", [
    (
        validation._validate_employee_organization,
        EMPLOYEE_ORGANIZATION,
    ),
    (
        validation._validate_department_organization,
        DEPARTMENT_ORGANIZATION,
    ),
    (
        validation._validate_employee_organization,
        rm.EmployeeOrganizationResult(FOUND, EMPLOYEE),
    ),
    (
        validation._validate_department_organization,
        rm.DepartmentOrganizationResult(FOUND, DEPARTMENT),
    ),
], ids=[
    "employee-complete",
    "department-complete",
    "employee-empty",
    "department-empty",
])
def test_accepts_consistent_organization(validate, result):
    validate(result)


ORGANIZATION_CASES = [
    (
        validation._validate_employee_organization,
        EMPLOYEE_ORGANIZATION, "department",
    ),
    (
        validation._validate_employee_organization,
        EMPLOYEE_ORGANIZATION, "office",
    ),
    (
        validation._validate_department_organization,
        DEPARTMENT_ORGANIZATION, "leader",
    ),
    (
        validation._validate_department_organization,
        DEPARTMENT_ORGANIZATION, "members",
    ),
    (
        validation._validate_department_organization,
        DEPARTMENT_ORGANIZATION, "offices",
    ),
    (
        validation._validate_department_organization,
        DEPARTMENT_ORGANIZATION, "projects",
    ),
]


@pytest.mark.parametrize(
    "validate,result,collection", ORGANIZATION_CASES,
    ids=[
        "employee-department",
        "employee-office",
        "department-leader",
        "department-members",
        "department-offices",
        "department-projects",
    ],
)
@pytest.mark.parametrize("conflict", [
    "source_id",
    "target_id",
    "relationship_type",
    "direction",
])
def test_rejects_conflicting_organization(
    validate, result, collection, conflict,
):
    value = getattr(result, collection)
    item = value[0] if isinstance(value, tuple) else value
    edge = item.evidence

    if conflict == "source_id":
        edge = replace(
            edge, source=replace(edge.source, business_id="OTHER-1"),
        )
    elif conflict == "target_id":
        edge = replace(
            edge, target=replace(edge.target, business_id="OTHER-1"),
        )
    elif conflict == "relationship_type":
        edge = replace(edge, relationship_type="REPORTS_TO")
    elif conflict == "direction":
        edge = replace(edge, source=edge.target, target=edge.source)

    invalid_item = replace(item, evidence=edge)
    invalid_value = (
        (invalid_item,) if isinstance(value, tuple) else invalid_item
    )
    invalid_result = replace(result, **{collection: invalid_value})

    with pytest.raises(validation.RetrievalSemanticError):
        validate(invalid_result)


@pytest.mark.parametrize("validate,result", [
    (
        validation._validate_employee_organization,
        rm.EmployeeOrganizationResult(FOUND),
    ),
    (
        validation._validate_department_organization,
        rm.DepartmentOrganizationResult(FOUND),
    ),
])
def test_rejects_missing_organization_anchor(validate, result):
    with pytest.raises(validation.RetrievalSemanticError):
        validate(result)


def test_preserves_department_membership_diagnostics():
    result = replace(
        DEPARTMENT_ORGANIZATION,
        members=(),
        issues=(
            rm.DataIssue(rm.IssueCode.LEADER_MEMBERSHIP_MISMATCH, 1),
        ),
    )
    validation._validate_department_organization(result)


def test_accepts_truncated_department_members():
    result = replace(
        DEPARTMENT_ORGANIZATION,
        members=(),
        members_truncated=True,
    )
    validation._validate_department_organization(result)


OTHER_PROJECT = rm.ProjectSummary("PRJ-2", "Platform", "active")
OTHER_PROJECT_ID = rm.EntityIdentity("Project", "PRJ-2")

PROJECT_OWNER = rm.ProjectOwnership(DEPARTMENT, OWNS)

PROJECT_REQUIREMENT = rm.SkillRequirement(
    "S-1", "SQL", "advanced",
    rm.EdgeEvidence(
        PROJECT_ID, "REQUIRES_SKILL",
        rm.EntityIdentity("Skill", "S-1"),
    ),
)

PROJECT_STAFFING = rm.ProjectStaffingResult(
    FOUND,
    PROJECT,
    PROJECT_OWNER,
    rm.ProjectManagement(
        MANAGER,
        rm.EdgeEvidence(MANAGER_ID, "MANAGES", PROJECT_ID),
    ),
    (
        rm.ProjectAssignment(
            EMPLOYEE, "Engineer", 25, DAY, DAY,
            rm.EdgeEvidence(SOURCE, "WORKS_ON", PROJECT_ID),
        ),
    ),
)

PROJECT_DEPENDENCIES = rm.ProjectDependenciesResult(
    FOUND,
    PROJECT,
    (
        rm.ProjectDependency(
            OTHER_PROJECT,
            rm.EdgeEvidence(
                PROJECT_ID, "DEPENDS_ON", OTHER_PROJECT_ID,
            ),
        ),
    ),
    (
        rm.ProjectDependency(
            OTHER_PROJECT,
            rm.EdgeEvidence(
                OTHER_PROJECT_ID, "DEPENDS_ON", PROJECT_ID,
            ),
        ),
    ),
)

PROJECT_CONTEXT = rm.ProjectContextResult(
    FOUND,
    PROJECT,
    rm.ProjectDetails("Description", "high", DAY, DAY),
    PROJECT_OWNER,
    (
        rm.ProjectClient(
            "C-1", "Client", "Software", "Sweden",
            rm.EdgeEvidence(
                PROJECT_ID, "DELIVERED_FOR",
                rm.EntityIdentity("Client", "C-1"),
            ),
        ),
    ),
    (
        rm.ProjectTechnology(
            "T-1", "Python", "Languages",
            rm.EdgeEvidence(
                PROJECT_ID, "USES_TECHNOLOGY",
                rm.EntityIdentity("Technology", "T-1"),
            ),
        ),
    ),
    (PROJECT_REQUIREMENT,),
)


@pytest.mark.parametrize("validate,result", [
    (validation._validate_project_staffing, PROJECT_STAFFING),
    (validation._validate_project_dependencies, PROJECT_DEPENDENCIES),
    (validation._validate_project_context, PROJECT_CONTEXT),
    (
        validation._validate_project_staffing,
        rm.ProjectStaffingResult(FOUND, PROJECT),
    ),
    (
        validation._validate_project_dependencies,
        rm.ProjectDependenciesResult(FOUND, PROJECT),
    ),
    (
        validation._validate_project_context,
        rm.ProjectContextResult(FOUND, PROJECT),
    ),
], ids=[
    "staffing-complete",
    "dependencies-complete",
    "context-complete",
    "staffing-empty",
    "dependencies-empty",
    "context-empty",
])
def test_accepts_consistent_project_evidence(validate, result):
    validate(result)


PROJECT_CASES = [
    (
        validation._validate_project_staffing,
        PROJECT_STAFFING, "owner",
    ),
    (
        validation._validate_project_staffing,
        PROJECT_STAFFING, "manager",
    ),
    (
        validation._validate_project_staffing,
        PROJECT_STAFFING, "assignments",
    ),
    (
        validation._validate_project_dependencies,
        PROJECT_DEPENDENCIES, "prerequisites",
    ),
    (
        validation._validate_project_dependencies,
        PROJECT_DEPENDENCIES, "dependents",
    ),
    (
        validation._validate_project_context,
        PROJECT_CONTEXT, "owner",
    ),
    (
        validation._validate_project_context,
        PROJECT_CONTEXT, "clients",
    ),
    (
        validation._validate_project_context,
        PROJECT_CONTEXT, "technologies",
    ),
    (
        validation._validate_project_context,
        PROJECT_CONTEXT, "requirements",
    ),
]


@pytest.mark.parametrize(
    "validate,result,collection", PROJECT_CASES,
    ids=[
        "staffing-owner",
        "staffing-manager",
        "staffing-assignments",
        "prerequisites",
        "dependents",
        "context-owner",
        "context-clients",
        "context-technologies",
        "context-requirements",
    ],
)
@pytest.mark.parametrize("conflict", [
    "source_id",
    "target_id",
    "relationship_type",
    "direction",
])
def test_rejects_conflicting_project_evidence(
    validate, result, collection, conflict,
):
    value = getattr(result, collection)
    item = value[0] if isinstance(value, tuple) else value
    edge = item.evidence

    if conflict == "source_id":
        edge = replace(
            edge, source=replace(edge.source, business_id="OTHER-1"),
        )
    elif conflict == "target_id":
        edge = replace(
            edge, target=replace(edge.target, business_id="OTHER-1"),
        )
    elif conflict == "relationship_type":
        edge = replace(edge, relationship_type="REPORTS_TO")
    elif conflict == "direction":
        edge = replace(edge, source=edge.target, target=edge.source)

    invalid_item = replace(item, evidence=edge)
    invalid_value = (
        (invalid_item,) if isinstance(value, tuple) else invalid_item
    )
    invalid_result = replace(result, **{collection: invalid_value})

    with pytest.raises(validation.RetrievalSemanticError):
        validate(invalid_result)


@pytest.mark.parametrize("validate,result", [
    (
        validation._validate_project_staffing,
        rm.ProjectStaffingResult(FOUND),
    ),
    (
        validation._validate_project_dependencies,
        rm.ProjectDependenciesResult(FOUND),
    ),
    (
        validation._validate_project_context,
        rm.ProjectContextResult(FOUND),
    ),
])
def test_rejects_missing_project_anchor(validate, result):
    with pytest.raises(validation.RetrievalSemanticError):
        validate(result)


def test_accepts_staffing_with_missing_manager_assignment():
    result = replace(
        PROJECT_STAFFING,
        assignments=(),
        issues=(
            rm.DataIssue(rm.IssueCode.MISSING_MANAGER_ASSIGNMENT, 1),
        ),
    )
    validation._validate_project_staffing(result)


def test_accepts_truncated_project_dependencies():
    result = replace(
        PROJECT_DEPENDENCIES,
        dependents=(),
        dependents_truncated=True,
    )
    validation._validate_project_dependencies(result)


def test_accepts_truncated_project_requirements():
    result = replace(
        PROJECT_CONTEXT,
        requirements=(),
        requirements_truncated=True,
    )
    validation._validate_project_context(result)


SECOND_REQUIREMENT = rm.SkillRequirement(
    "S-2", "Python", "intermediate",
    rm.EdgeEvidence(
        PROJECT_ID, "REQUIRES_SKILL",
        rm.EntityIdentity("Skill", "S-2"),
    ),
)

FIRST_PROOF = rm.SkillCoverageEvidence(
    PROJECT_REQUIREMENT,
    "expert",
    rm.EdgeEvidence(
        SOURCE, "HAS_SKILL",
        rm.EntityIdentity("Skill", "S-1"),
    ),
)

SECOND_PROOF = rm.SkillCoverageEvidence(
    SECOND_REQUIREMENT,
    "intermediate",
    rm.EdgeEvidence(
        SOURCE, "HAS_SKILL",
        rm.EntityIdentity("Skill", "S-2"),
    ),
)

COVERAGE_CANDIDATE = rm.SkillCoverageCandidate(
    EMPLOYEE, (FIRST_PROOF, SECOND_PROOF),
)

SKILL_COVERAGE = rm.RecordedSkillCoverageResult(
    FOUND,
    PROJECT,
    rm.CoverageAssessment.ASSESSED,
    (PROJECT_REQUIREMENT, SECOND_REQUIREMENT),
    (COVERAGE_CANDIDATE,),
)


@pytest.mark.parametrize("result", [
    SKILL_COVERAGE,
    replace(SKILL_COVERAGE, candidates=()),
    replace(SKILL_COVERAGE, truncated=True),
    rm.RecordedSkillCoverageResult(
        FOUND, PROJECT, rm.CoverageAssessment.INDETERMINATE,
    ),
    rm.RecordedSkillCoverageResult(
        FOUND, PROJECT, rm.CoverageAssessment.REQUIREMENT_LIMIT,
    ),
])
def test_accepts_consistent_skill_coverage(result):
    validation._validate_recorded_skill_coverage(result)


@pytest.mark.parametrize("result", [
    replace(SKILL_COVERAGE, assessment=None),
    replace(SKILL_COVERAGE, assessment="invalid"),
    replace(SKILL_COVERAGE, assessment="assessed"),
    replace(SKILL_COVERAGE, requirements=(), candidates=()),
    replace(
        SKILL_COVERAGE,
        assessment=rm.CoverageAssessment.INDETERMINATE,
    ),
    replace(
        SKILL_COVERAGE,
        assessment=rm.CoverageAssessment.REQUIREMENT_LIMIT,
    ),
    rm.RecordedSkillCoverageResult(
        rm.LookupStatus.NOT_FOUND,
        assessment=rm.CoverageAssessment.ASSESSED,
    ),
], ids=[
    "missing-assessment",
    "invalid-assessment",
    "raw-string-assessment",
    "assessed-without-requirements",
    "indeterminate-with-evidence",
    "requirement-limit-with-evidence",
    "not-found-with-assessment",
])
def test_rejects_inconsistent_coverage_assessment(result):
    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(result)


@pytest.mark.parametrize("proof", [
    replace(
        FIRST_PROOF,
        evidence=replace(FIRST_PROOF.evidence, source=MANAGER_ID),
    ),
    replace(
        FIRST_PROOF,
        evidence=replace(
            FIRST_PROOF.evidence,
            target=rm.EntityIdentity("Skill", "S-2"),
        ),
    ),
    replace(
        FIRST_PROOF,
        evidence=replace(
            FIRST_PROOF.evidence,
            relationship_type="REQUIRES_SKILL",
        ),
    ),
    replace(FIRST_PROOF, recorded_proficiency="beginner"),
    replace(FIRST_PROOF, recorded_proficiency="invalid"),
    replace(
        FIRST_PROOF,
        requirement=replace(
            PROJECT_REQUIREMENT, required_proficiency="beginner",
        ),
    ),
    replace(
        FIRST_PROOF,
        requirement=replace(PROJECT_REQUIREMENT, skill_id="S-3"),
    ),
], ids=[
    "wrong-employee",
    "wrong-skill",
    "wrong-relationship",
    "insufficient-proficiency",
    "invalid-proficiency",
    "conflicting-requirement",
    "unknown-requirement",
])
def test_rejects_conflicting_skill_proof(proof):
    candidate = replace(
        COVERAGE_CANDIDATE, skills=(proof, SECOND_PROOF),
    )
    result = replace(SKILL_COVERAGE, candidates=(candidate,))

    with pytest.raises(validation.RetrievalSemanticError):
        validation._validate_recorded_skill_coverage(result)


@pytest.mark.parametrize("result", [
    replace(SKILL_COVERAGE, project=None),
    replace(SKILL_COVERAGE, requirements=()),
    replace(
        SKILL_COVERAGE,
        requirements=(PROJECT_REQUIREMENT, PROJECT_REQUIREMENT),
    ),
    replace(
        SKILL_COVERAGE,
        requirements=(
            replace(
                PROJECT_REQUIREMENT,
                required_proficiency="invalid",
            ),
        ),
    ),
    replace(
        SKILL_COVERAGE,
        requirements=(
            replace(
                PROJECT_REQUIREMENT,
                evidence=replace(
                    PROJECT_REQUIREMENT.evidence,
                    source=OTHER_PROJECT_ID,
                ),
            ),
            SECOND_REQUIREMENT,
        ),
        candidates=(),
    ),
    replace(
        SKILL_COVERAGE,
        candidates=(
            replace(COVERAGE_CANDIDATE, skills=(FIRST_PROOF,)),
        ),
    ),
    replace(
        SKILL_COVERAGE,
        candidates=(
            replace(
                COVERAGE_CANDIDATE,
                skills=(FIRST_PROOF, SECOND_PROOF, FIRST_PROOF),
            ),
        ),
    ),
], ids=[
    "missing-anchor",
    "missing-requirements",
    "duplicate-requirements",
    "invalid-required-proficiency",
    "wrong-requirement-project",
    "incomplete-coverage",
    "duplicate-proofs",
])
def test_rejects_inconsistent_skill_coverage(result):
    with pytest.raises(validation.RetrievalSemanticError):
        validation._validate_recorded_skill_coverage(result)


VALID_RESULTS = [
    rm.EmployeeProjectsResult(
        FOUND, EMPLOYEE, (CASES[0][3],),
    ),
    rm.EmployeeSkillsResult(
        FOUND, EMPLOYEE, (CASES[1][3],),
    ),
    rm.EmployeeTechnologiesResult(
        FOUND, EMPLOYEE, (CASES[2][3],),
    ),
    rm.ManagementChainResult(
        FOUND, EMPLOYEE, (FIRST_HOP, SECOND_HOP),
        rm.ChainTermination.MISSING_MANAGER,
    ),
    rm.DirectReportsResult(
        FOUND, MANAGER, (DIRECT_REPORT,),
    ),
    EMPLOYEE_ORGANIZATION,
    DEPARTMENT_ORGANIZATION,
    PROJECT_STAFFING,
    PROJECT_DEPENDENCIES,
    PROJECT_CONTEXT,
    SKILL_COVERAGE,
]

NON_FOUND_STATUSES = [
    rm.LookupStatus.NOT_FOUND,
    rm.LookupStatus.AMBIGUOUS_ANCHOR,
    rm.LookupStatus.MALFORMED_ANCHOR,
]


@pytest.mark.parametrize(
    "result", VALID_RESULTS,
    ids=lambda result: type(result).__name__,
)
def test_public_validator_accepts_supported_results(result):
    validation.validate_retrieval_semantics(result)


@pytest.mark.parametrize(
    "result", VALID_RESULTS,
    ids=lambda result: type(result).__name__,
)
@pytest.mark.parametrize("lookup", NON_FOUND_STATUSES)
def test_public_validator_accepts_empty_non_found_results(result, lookup):
    validation.validate_retrieval_semantics(type(result)(lookup))


@pytest.mark.parametrize(
    "result", VALID_RESULTS,
    ids=lambda result: type(result).__name__,
)
@pytest.mark.parametrize("lookup", NON_FOUND_STATUSES)
def test_public_validator_rejects_non_found_evidence(result, lookup):
    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(
            replace(result, lookup=lookup),
        )


@pytest.mark.parametrize(
    "result", VALID_RESULTS,
    ids=lambda result: type(result).__name__,
)
def test_public_validator_rejects_missing_found_anchor(result):
    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(type(result)(FOUND))


def test_public_validator_rejects_unsupported_result_type():
    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(object())


def test_public_validator_rejects_unsupported_lookup_status():
    result = rm.EmployeeSkillsResult("invalid")

    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(result)


def test_public_validator_rejects_non_found_unanchored_evidence():
    result = rm.EmployeeSkillsResult(
        rm.LookupStatus.NOT_FOUND,
        skills=(CASES[1][3],),
    )

    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(result)


def test_public_validator_rejects_non_found_project_details():
    result = rm.ProjectContextResult(
        rm.LookupStatus.NOT_FOUND,
        details=PROJECT_CONTEXT.details,
    )

    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(result)


def test_public_validator_preserves_non_found_diagnostics():
    result = rm.EmployeeSkillsResult(
        rm.LookupStatus.MALFORMED_ANCHOR,
        issues=(
            rm.DataIssue(rm.IssueCode.MALFORMED_PROPERTIES, 1),
        ),
        rejected_collections=frozenset({"skills"}),
    )

    validation.validate_retrieval_semantics(result)


def test_public_validator_rejects_conflicting_found_evidence():
    skill = CASES[1][3]
    invalid_skill = replace(
        skill,
        evidence=replace(skill.evidence, source=MANAGER_ID),
    )
    result = rm.EmployeeSkillsResult(
        FOUND, EMPLOYEE, (invalid_skill,),
    )

    with pytest.raises(validation.RetrievalSemanticError):
        validation.validate_retrieval_semantics(result)
