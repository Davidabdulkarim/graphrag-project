"""Semantic consistency validation for typed retrieval results."""

from graphrag import retrieval_models as rm
from graphrag.synthetic_data.schema import Proficiency, RelationshipType

_PROFICIENCY_RANK = {
    Proficiency.BEGINNER: 0,
    Proficiency.INTERMEDIATE: 1,
    Proficiency.ADVANCED: 2,
    Proficiency.EXPERT: 3,
}

RetrievalResult = (
    rm.EmployeeProjectsResult | rm.EmployeeSkillsResult | rm.EmployeeTechnologiesResult
    | rm.DirectReportsResult | rm.ManagementChainResult | rm.EmployeeOrganizationResult
    | rm.DepartmentOrganizationResult | rm.ProjectStaffingResult | rm.ProjectDependenciesResult
    | rm.ProjectContextResult | rm.RecordedSkillCoverageResult
)


class RetrievalSemanticError(ValueError):
    """A retrieval result contains inconsistent semantic evidence."""


def _validate_edge(
    evidence: rm.EdgeEvidence,
    source: rm.EntityIdentity,
    relationship_type: RelationshipType,
    target: rm.EntityIdentity,
) -> None:
    """Require evidence to match the expected directed relationship."""
    expected = rm.EdgeEvidence(source, relationship_type, target)
    if evidence != expected:
        raise RetrievalSemanticError(
            "Relationship evidence conflicts with the expected semantic contract."
        )


def _employee_identity(employee: rm.EmployeeSummary | None) -> rm.EntityIdentity:
    """Require an employee anchor and return its identity."""
    if not isinstance(employee, rm.EmployeeSummary):
        raise RetrievalSemanticError(
            "Retrieval result requires an employee anchor."
        )
    return rm.EntityIdentity("Employee", employee.employee_id)


def _validate_employee_projects(result: rm.EmployeeProjectsResult) -> None:
    """Validate employee project assignment evidence."""
    source = _employee_identity(result.employee)

    for assignment in result.assignments:
        _validate_edge(
            assignment.evidence,
            source,
            "WORKS_ON",
            rm.EntityIdentity("Project", assignment.project.project_id),
        )


def _validate_employee_skills(result: rm.EmployeeSkillsResult) -> None:
    """Validate employee skill evidence."""
    source = _employee_identity(result.employee)

    for skill in result.skills:
        _validate_edge(
            skill.evidence,
            source,
            "HAS_SKILL",
            rm.EntityIdentity("Skill", skill.skill_id),
        )


def _validate_employee_technologies(result: rm.EmployeeTechnologiesResult) -> None:
    """Validate employee technology experience evidence."""
    source = _employee_identity(result.employee)

    for technology in result.technologies:
        _validate_edge(
            technology.evidence,
            source,
            "HAS_EXPERIENCE_WITH",
            rm.EntityIdentity("Technology", technology.technology_id),
        )


def _validate_management_chain(result: rm.ManagementChainResult) -> None:
    """Validate the continuous, acyclic prefix of a reporting chain."""
    if not isinstance(result.termination, rm.ChainTermination):
        raise RetrievalSemanticError(
            "Management chain requires a valid termination."
        )
    validate_management_prefix(result.employee, result.hops)


def validate_management_prefix(employee: rm.EmployeeSummary, hops: tuple[rm.ManagementHop, ...]) -> None:
    """Validate visible hops without making a claim about a restricted continuation."""
    source = _employee_identity(employee)
    visited = {source}

    for hop in hops:
        target = _employee_identity(hop.manager)

        _validate_edge(hop.evidence, source, "REPORTS_TO", target)

        if target in visited:
            raise RetrievalSemanticError(
                "Management chain contains a repeated employee identity."
            )

        visited.add(target)
        source = target


def _validate_direct_reports(result: rm.DirectReportsResult) -> None:
    """Validate incoming reporting relationships to the manager."""
    target = _employee_identity(result.manager)

    for report in result.reports:
        source = _employee_identity(report.employee)
        _validate_edge(report.evidence, source, "REPORTS_TO", target)


def _department_identity(
    department: rm.DepartmentSummary | None,
) -> rm.EntityIdentity:
    """Require a department summary and return its identity."""
    if not isinstance(department, rm.DepartmentSummary):
        raise RetrievalSemanticError(
            "Retrieval result requires a department summary."
        )
    return rm.EntityIdentity("Department", department.department_id)


def _validate_employee_organization(
    result: rm.EmployeeOrganizationResult,
) -> None:
    """Validate employee department and base office evidence."""
    source = _employee_identity(result.employee)

    if result.department is not None:
        _validate_edge(
            result.department.evidence,
            source,
            "WORKS_IN",
            _department_identity(result.department.department),
        )

    if result.office is not None:
        _validate_edge(
            result.office.evidence,
            source,
            "BASED_AT",
            rm.EntityIdentity("Office", result.office.office.office_id),
        )


def _validate_department_organization(
    result: rm.DepartmentOrganizationResult,
) -> None:
    """Validate department leadership, membership, offices and projects."""
    department = _department_identity(result.department)

    if result.leader is not None:
        _validate_edge(
            result.leader.evidence,
            _employee_identity(result.leader.employee),
            "LEADS",
            department,
        )

    for member in result.members:
        _validate_edge(
            member.evidence,
            _employee_identity(member.employee),
            "WORKS_IN",
            department,
        )

    for office in result.offices:
        _validate_edge(
            office.evidence,
            department,
            "LOCATED_AT",
            rm.EntityIdentity("Office", office.office.office_id),
        )

    for project in result.projects:
        _validate_edge(
            project.evidence,
            department,
            "OWNS",
            rm.EntityIdentity("Project", project.project.project_id),
        )


def _project_identity(project: rm.ProjectSummary | None) -> rm.EntityIdentity:
    """Require a project summary and return its identity."""
    if not isinstance(project, rm.ProjectSummary):
        raise RetrievalSemanticError(
            "Retrieval result requires a project summary."
        )
    return rm.EntityIdentity("Project", project.project_id)


def _validate_project_owner(
    owner: rm.ProjectOwnership | None,
    project: rm.EntityIdentity,
) -> None:
    """Validate optional project ownership evidence."""
    if owner is not None:
        _validate_edge(
            owner.evidence,
            _department_identity(owner.department),
            "OWNS",
            project,
        )


def _validate_skill_requirement(
    requirement: rm.SkillRequirement,
    project: rm.EntityIdentity,
) -> None:
    """Validate project skill requirement evidence."""
    _validate_edge(
        requirement.evidence,
        project,
        "REQUIRES_SKILL",
        rm.EntityIdentity("Skill", requirement.skill_id),
    )


def _validate_project_staffing(result: rm.ProjectStaffingResult) -> None:
    """Validate project ownership, management and assignment evidence."""
    validate_staffing_edges(result.project, result.owner, result.manager, result.assignments)


def validate_staffing_edges(
    anchor: rm.ProjectSummary, owner: rm.ProjectOwnership | None,
    manager: rm.ProjectManagement | None, assignments: tuple[rm.ProjectAssignment, ...],
) -> None:
    project = _project_identity(anchor)
    _validate_project_owner(owner, project)
    if manager is not None:
        _validate_edge(
            manager.evidence,
            _employee_identity(manager.employee),
            "MANAGES",
            project,
        )

    for assignment in assignments:
        _validate_edge(
            assignment.evidence,
            _employee_identity(assignment.employee),
            "WORKS_ON",
            project,
        )


def _validate_project_dependencies(
    result: rm.ProjectDependenciesResult,
) -> None:
    """Validate outgoing prerequisites and incoming dependents."""
    project = _project_identity(result.project)

    for prerequisite in result.prerequisites:
        _validate_edge(
            prerequisite.evidence,
            project,
            "DEPENDS_ON",
            _project_identity(prerequisite.project),
        )

    for dependent in result.dependents:
        _validate_edge(
            dependent.evidence,
            _project_identity(dependent.project),
            "DEPENDS_ON",
            project,
        )


def _validate_project_context(result: rm.ProjectContextResult) -> None:
    """Validate project ownership, clients, technologies and requirements."""
    project = _project_identity(result.project)

    validate_context_edges(result.project, result.owner, result.technologies, result.requirements)

    for client in result.clients:
        _validate_edge(
            client.evidence,
            project,
            "DELIVERED_FOR",
            rm.EntityIdentity("Client", client.client_id),
        )


def validate_context_edges(
    anchor: rm.ProjectSummary, owner: rm.ProjectOwnership | None,
    technologies: tuple[rm.ProjectTechnology, ...], requirements: tuple[rm.SkillRequirement, ...],
) -> None:
    project = _project_identity(anchor)
    _validate_project_owner(owner, project)
    for technology in technologies:
        _validate_edge(
            technology.evidence,
            project,
            "USES_TECHNOLOGY",
            rm.EntityIdentity("Technology", technology.technology_id),
        )

    for requirement in requirements:
        _validate_skill_requirement(requirement, project)


def _validate_recorded_skill_coverage(
    result: rm.RecordedSkillCoverageResult,
) -> None:
    """Validate project requirements and complete candidate skill proofs."""
    project = _project_identity(result.project)

    if not isinstance(result.assessment, rm.CoverageAssessment):
        raise RetrievalSemanticError(
            "Skill coverage requires a valid assessment."
        )

    if result.assessment == rm.CoverageAssessment.ASSESSED:
        if not result.requirements:
            raise RetrievalSemanticError(
                "Assessed skill coverage requires project requirements."
            )
    elif result.requirements or result.candidates:
        raise RetrievalSemanticError(
            "Unassessed skill coverage contains semantic evidence."
        )

    requirements = {}

    for requirement in result.requirements:
        _validate_skill_requirement(requirement, project)

        if requirement.required_proficiency not in _PROFICIENCY_RANK:
            raise RetrievalSemanticError(
                "Skill requirement contains an invalid proficiency."
            )

        if requirement.skill_id in requirements:
            raise RetrievalSemanticError(
                "Skill coverage contains duplicate requirements."
            )

        requirements[requirement.skill_id] = requirement

    for candidate in result.candidates:
        employee = _employee_identity(candidate.employee)
        covered = set()

        for proof in candidate.skills:
            requirement = proof.requirement
            skill_id = requirement.skill_id

            if requirements.get(skill_id) != requirement:
                raise RetrievalSemanticError(
                    "Candidate proof conflicts with the project requirements."
                )

            _validate_edge(
                proof.evidence,
                employee,
                "HAS_SKILL",
                rm.EntityIdentity("Skill", skill_id),
            )

            if (
                proof.recorded_proficiency not in _PROFICIENCY_RANK
                or _PROFICIENCY_RANK[proof.recorded_proficiency]
                < _PROFICIENCY_RANK[requirement.required_proficiency]
            ):
                raise RetrievalSemanticError(
                    "Candidate proof does not satisfy the required proficiency."
                )

            if skill_id in covered:
                raise RetrievalSemanticError(
                    "Candidate contains duplicate skill proofs."
                )

            covered.add(skill_id)

        if covered != requirements.keys():
            raise RetrievalSemanticError(
                "Candidate does not cover all project requirements."
            )


_VALIDATORS = {
    rm.EmployeeProjectsResult: _validate_employee_projects,
    rm.EmployeeSkillsResult: _validate_employee_skills,
    rm.EmployeeTechnologiesResult: _validate_employee_technologies,
    rm.ManagementChainResult: _validate_management_chain,
    rm.DirectReportsResult: _validate_direct_reports,
    rm.EmployeeOrganizationResult: _validate_employee_organization,
    rm.DepartmentOrganizationResult: _validate_department_organization,
    rm.ProjectStaffingResult: _validate_project_staffing,
    rm.ProjectDependenciesResult: _validate_project_dependencies,
    rm.ProjectContextResult: _validate_project_context,
    rm.RecordedSkillCoverageResult: _validate_recorded_skill_coverage,
}


_EVIDENCE_FIELDS = {
    rm.EmployeeProjectsResult: ("employee", "assignments"),
    rm.EmployeeSkillsResult: ("employee", "skills"),
    rm.EmployeeTechnologiesResult: ("employee", "technologies"),
    rm.ManagementChainResult: ("employee", "hops", "termination"),
    rm.DirectReportsResult: ("manager", "reports"),
    rm.EmployeeOrganizationResult: ("employee", "department", "office"),
    rm.DepartmentOrganizationResult: (
        "department", "leader", "members", "offices", "projects",
    ),
    rm.ProjectStaffingResult: (
        "project", "owner", "manager", "assignments",
    ),
    rm.ProjectDependenciesResult: (
        "project", "prerequisites", "dependents",
    ),
    rm.ProjectContextResult: (
        "project", "details", "owner", "clients",
        "technologies", "requirements",
    ),
    rm.RecordedSkillCoverageResult: (
        "project", "assessment", "requirements", "candidates",
    ),
}


def validate_retrieval_semantics(result: RetrievalResult) -> None:
    """Require a supported retrieval result with consistent semantic evidence."""
    result_type = type(result)
    validator = _VALIDATORS.get(result_type)

    if validator is None:
        raise RetrievalSemanticError(
            "Unsupported retrieval result type."
        )

    if not isinstance(result.lookup, rm.LookupStatus):
        raise RetrievalSemanticError(
            "Unsupported retrieval lookup status."
        )

    if result.lookup == rm.LookupStatus.FOUND:
        validator(result)
        return

    if any(
        getattr(result, field) not in (None, ())
        for field in _EVIDENCE_FIELDS[result_type]
    ):
        raise RetrievalSemanticError(
            "Non-found retrieval result contains semantic evidence."
        )
