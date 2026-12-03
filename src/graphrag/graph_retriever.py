"""Read the enterprise graph through predefined, parameterized operations."""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from heapq import nsmallest
from math import isfinite
from typing import Any, Literal, TypeVar

from neo4j import ManagedTransaction, Session, unit_of_work
from neo4j.exceptions import DriverError, Neo4jError

from graphrag.retrieval_models import (
    ChainTermination,
    CoverageAssessment,
    DataIssue,
    DepartmentSummary,
    EdgeEvidence,
    EmployeeSummary,
    EntityCandidate,
    EntityIdentity,
    EntityMatchBasis,
    EntityResolutionResult,
    EntityResolutionStatus,
    IssueCode,
    LookupStatus,
    ManagementChainResult,
    ManagementHop,
    ProjectAssignment,
    ProjectManagement,
    ProjectOwnership,
    ProjectStaffingResult,
    ProjectSummary,
    RecordedSkillCoverageResult,
    SkillCoverageCandidate,
    SkillCoverageEvidence,
    SkillRequirement,
)
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS, _validate_graph_id
from graphrag.synthetic_data.schema import EmploymentStatus, EntityType, Proficiency, ProjectStatus, RelationshipType

_RESULT_LIMIT = 100
_MANAGEMENT_DEPTH = 16
_REQUIREMENT_LIMIT = 50
_TRANSACTION_TIMEOUT = 5.0
_PROFICIENCY_RANK = {
    Proficiency.BEGINNER: 0,
    Proficiency.INTERMEDIATE: 1,
    Proficiency.ADVANCED: 2,
    Proficiency.EXPERT: 3,
}
_T = TypeVar("_T")
_Fields = Mapping[str, Any]


class RetrievalError(RuntimeError):
    """A managed retrieval transaction failed."""


def _read(session: Session, operation: str, work: Callable[[ManagedTransaction], _T]) -> _T:
    try:
        return session.execute_read(unit_of_work(timeout=_TRANSACTION_TIMEOUT)(work))
    except (DriverError, Neo4jError):
        pass
    # Raise outside the handler so a public error does not retain driver details.
    raise RetrievalError(f"{operation} failed (database)")


def _validate_id(value: object, field: str) -> None:
    _validate_graph_id(value, field)
    if value == "":
        raise ValueError(f"{field} must not be empty")


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _string_property(expression: str) -> str:
    """Project a stored string or null from a module-defined property reference."""
    return f"CASE WHEN {expression} IS :: STRING NOT NULL THEN {expression} END"


def _node_projection(alias: str, label: EntityType, *fields: str) -> str:
    """Project an identity and string fields named by module-defined identifiers."""
    identifier = ENTITY_ID_FIELDS[label]
    extra = "".join(f", {field}: {_string_property(f'{alias}.{field}')}" for field in fields)
    return (
        f"{{id: {_string_property(f'{alias}.{identifier}')}, token: elementId({alias}), labels: labels({alias}), "
        f"matches: COUNT {{ MATCH (same:{label} {{{identifier}: {alias}.{identifier}}}) }}"
        f"{extra}}}"
    )


_EMPLOYEE_FIELDS = ("first_name", "last_name", "job_title")
_PROJECT_ANCHOR = (
    f"MATCH (node:Project {{{ENTITY_ID_FIELDS['Project']}: $id}}) "
    "RETURN {token: elementId(node), labels: labels(node), "
    f"name: {_string_property('node.name')}, status: {_string_property('node.status')}}} AS node LIMIT 2"
)
_EMPLOYEE_ANCHOR = (
    f"MATCH (node:Employee {{{ENTITY_ID_FIELDS['Employee']}: $id}}) "
    "RETURN {token: elementId(node), labels: labels(node), "
    f"id: {_string_property('node.employee_id')}, "
    + ", ".join(f"{field}: {_string_property(f'node.{field}')}" for field in _EMPLOYEE_FIELDS)
    + "} AS node LIMIT 2"
)
_REPORTS_TO = (
    "MATCH (employee)-[:REPORTS_TO]->(manager) WHERE elementId(employee) = $token "
    "WITH manager LIMIT 2 "
    f"RETURN {_node_projection('manager', 'Employee', *_EMPLOYEE_FIELDS)} AS node"
)
_REQUIREMENTS = (
    "MATCH (project)-[relationship:REQUIRES_SKILL]->(skill) WHERE elementId(project) = $token "
    "WITH skill, relationship LIMIT $edge_limit "
    f"RETURN {_node_projection('skill', 'Skill', 'name')} AS skill, "
    f"{_string_property('relationship.required_proficiency')} AS proficiency"
)
_SKILL_CANDIDATES = (
    "UNWIND $skill_tokens AS skill_token "
    "MATCH (skill) WHERE elementId(skill) = skill_token "
    "MATCH (employee)-[relationship:HAS_SKILL]->(skill) "
    "WITH employee, skill_token, count(relationship) AS edge_count, "
    "head(collect(relationship.proficiency)) AS proficiency "
    "WITH employee, collect({token: skill_token, edge_count: edge_count, "
    f"proficiency: {_string_property('proficiency')}}}) AS skills "
    f"RETURN {_node_projection('employee', 'Employee', *_EMPLOYEE_FIELDS, 'employment_status')} AS employee, skills"
)


def _staffing_query(
    kind: RelationshipType, label: EntityType, fields: tuple[str, ...], *, assignment: bool = False
) -> str:
    endpoint = _node_projection("endpoint", label, *fields)
    properties = (
        f", {_string_property('edge.role')} AS role, "
        "CASE WHEN edge.allocation_percentage IS :: INTEGER NOT NULL "
        "OR edge.allocation_percentage IS :: FLOAT NOT NULL THEN edge.allocation_percentage END AS allocation, "
        "CASE WHEN edge.start_date IS :: DATE NOT NULL THEN toString(edge.start_date) END AS start_date, "
        "CASE WHEN edge.end_date IS :: DATE NOT NULL THEN toString(edge.end_date) END AS end_date"
        if assignment
        else ""
    )
    selected_edge = ", head(collect(relationship)) AS edge" if assignment else ""
    return (
        f"MATCH (endpoint)-[relationship:{kind}]->(project) WHERE elementId(project) = $token "
        f"WITH endpoint, count(relationship) AS edge_count{selected_edge} "
        f"RETURN {endpoint} AS endpoint, edge_count{properties}"
    )


_OWNERS = _staffing_query("OWNS", "Department", ("name",))
_MANAGERS = _staffing_query("MANAGES", "Employee", _EMPLOYEE_FIELDS)
_ASSIGNMENTS = _staffing_query("WORKS_ON", "Employee", _EMPLOYEE_FIELDS, assignment=True)


def _anchor(
    tx: ManagedTransaction, query: str, identifier: str, label: EntityType,
) -> tuple[LookupStatus, _Fields | None]:
    records = list(tx.run(query, id=identifier))
    if not records:
        return LookupStatus.NOT_FOUND, None
    if len(records) != 1:
        return LookupStatus.AMBIGUOUS_ANCHOR, None
    node = records[0]["node"]
    if node["labels"] != [label]:
        return LookupStatus.MALFORMED_ANCHOR, None
    return LookupStatus.FOUND, node


def _project_anchor(
    tx: ManagedTransaction, project_id: str,
) -> tuple[LookupStatus, ProjectSummary | None, str | None]:
    lookup, node = _anchor(tx, _PROJECT_ANCHOR, project_id, "Project")
    if node is None:
        return lookup, None, None
    project = _project_summary(node, project_id)
    if project is not None:
        return lookup, project, node["token"]
    return LookupStatus.MALFORMED_ANCHOR, None, None


def _project_summary(node: _Fields, project_id: str) -> ProjectSummary | None:
    if _text(node["name"]) and node["status"] in tuple(ProjectStatus):
        return ProjectSummary(project_id, node["name"], ProjectStatus(node["status"]))
    return None


def _identity_issue(node: _Fields, label: EntityType) -> IssueCode | None:
    if node["labels"] != [label]:
        return IssueCode.MALFORMED_ENDPOINT
    try:
        _validate_id(node["id"], "stored business ID")
    except ValueError:
        return IssueCode.MALFORMED_ENDPOINT
    if node["matches"] != 1:
        return IssueCode.AMBIGUOUS_IDENTITY
    return None


def _endpoint_issue(node: _Fields, label: EntityType, *fields: str) -> IssueCode | None:
    issue = _identity_issue(node, label)
    if issue is None and not all(_text(node[field]) for field in fields):
        return IssueCode.MALFORMED_PROPERTIES
    return issue


def _employee(node: _Fields) -> EmployeeSummary:
    return EmployeeSummary(node["id"], node["first_name"], node["last_name"], node["job_title"])


def _edge(
    source_label: EntityType, source_id: str, kind: RelationshipType,
    target_label: EntityType, target_id: str,
) -> EdgeEvidence:
    return EdgeEvidence(EntityIdentity(source_label, source_id), kind, EntityIdentity(target_label, target_id))


def _summarize(issues: Counter[IssueCode]) -> tuple[DataIssue, ...]:
    return tuple(DataIssue(code, count) for code, count in sorted(issues.items()))


def _resolve_exact_id(
    tx: ManagedTransaction, entity_type: Literal["Employee", "Project"], identifier: str,
) -> EntityResolutionResult:
    query = _EMPLOYEE_ANCHOR if entity_type == "Employee" else _PROJECT_ANCHOR
    lookup, node = _anchor(tx, query, identifier, entity_type)
    if lookup == LookupStatus.NOT_FOUND:
        return EntityResolutionResult(EntityResolutionStatus.NOT_FOUND)

    if node is None:
        issue = (
            IssueCode.AMBIGUOUS_IDENTITY
            if lookup == LookupStatus.AMBIGUOUS_ANCHOR
            else IssueCode.MALFORMED_ENDPOINT
        )
        return EntityResolutionResult(EntityResolutionStatus.INDETERMINATE, issues=(DataIssue(issue, 1),))

    summary: EmployeeSummary | ProjectSummary | None
    if entity_type == "Employee":
        summary = _employee(node) if all(_text(node[field]) for field in _EMPLOYEE_FIELDS) else None
    else:
        summary = _project_summary(node, identifier)
    if summary is None:
        return EntityResolutionResult(
            EntityResolutionStatus.INDETERMINATE,
            issues=(DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),),
        )

    candidate = EntityCandidate(EntityIdentity(entity_type, identifier), summary, EntityMatchBasis.EXACT_ID)
    return EntityResolutionResult(EntityResolutionStatus.FOUND, (candidate,))


def resolve_entity(
    session: Session, entity_type: Literal["Employee", "Project"], value: str, *, match_by: Literal["id"],
) -> EntityResolutionResult:
    """Resolve an employee or project by its exact business ID."""
    if not isinstance(entity_type, str) or entity_type not in ("Employee", "Project"):
        raise ValueError("unsupported entity type")
    if not isinstance(match_by, str) or match_by != "id":
        raise ValueError("unsupported entity matching mode")
    _validate_id(value, "business ID")
    return _read(session, "Entity resolution", lambda tx: _resolve_exact_id(tx, entity_type, value))


@dataclass(frozen=True)
class _StaffingEdge:
    endpoint: _Fields
    properties: _Fields
    count: int


def _staffing_edges(tx: ManagedTransaction, query: str, token: str) -> Iterator[_StaffingEdge]:
    for record in tx.run(query, token=token):
        yield _StaffingEdge(record["endpoint"], record, record["edge_count"])


def _checked_endpoint(
    edge: _StaffingEdge, label: EntityType, issues: Counter[IssueCode], *fields: str,
) -> bool:
    issue = _endpoint_issue(edge.endpoint, label, *fields)
    if issue is not None:
        issues[issue] += 1
    if edge.count != 1:
        issues[IssueCode.DUPLICATE_EDGE] += 1
    return issue is None and edge.count == 1


def _single_staffing_endpoint(
    edges: Iterable[_StaffingEdge], label: EntityType, missing: IssueCode,
    issues: Counter[IssueCode], *fields: str,
) -> _Fields | None:
    selected = None
    endpoint_count = 0
    for edge in edges:
        endpoint_count += 1
        if _checked_endpoint(edge, label, issues, *fields):
            selected = edge.endpoint
    if not endpoint_count:
        issues[missing] += 1
    elif endpoint_count > 1:
        issues[IssueCode.CONFLICTING_EDGES] += 1
    return selected if endpoint_count == 1 else None


def _assignment(edge: _StaffingEdge, project_id: str) -> ProjectAssignment | None:
    role = edge.properties["role"]
    allocation = edge.properties["allocation"]
    if not (
        _text(role)
        and type(allocation) in (int, float)
        and isfinite(allocation)
        and 0 < allocation <= 100
    ):
        return None
    try:
        start = date.fromisoformat(edge.properties["start_date"])
        end = date.fromisoformat(edge.properties["end_date"])
    except (TypeError, ValueError):
        return None
    if start > end:
        return None
    employee = _employee(edge.endpoint)
    return ProjectAssignment(
        employee, role, float(allocation), start, end,
        _edge("Employee", employee.employee_id, "WORKS_ON", "Project", project_id),
    )


def _project_staffing(tx: ManagedTransaction, project_id: str) -> ProjectStaffingResult:
    lookup, project, token = _project_anchor(tx, project_id)
    if project is None or token is None:
        return ProjectStaffingResult(lookup)

    issues: Counter[IssueCode] = Counter()
    owner_node = _single_staffing_endpoint(
        _staffing_edges(tx, _OWNERS, token), "Department", IssueCode.MISSING_OWNER, issues, "name",
    )
    manager_node = _single_staffing_endpoint(
        _staffing_edges(tx, _MANAGERS, token), "Employee", IssueCode.MISSING_MANAGER, issues, *_EMPLOYEE_FIELDS,
    )
    owner = None
    if owner_node is not None:
        owner = ProjectOwnership(
            DepartmentSummary(owner_node["id"], owner_node["name"]),
            _edge("Department", owner_node["id"], "OWNS", "Project", project_id),
        )
    manager = None
    if manager_node is not None:
        manager = ProjectManagement(
            _employee(manager_node), _edge("Employee", manager_node["id"], "MANAGES", "Project", project_id),
        )

    assignments = []
    seen_assignment = False
    for edge in _staffing_edges(tx, _ASSIGNMENTS, token):
        seen_assignment = True
        if _checked_endpoint(edge, "Employee", issues, *_EMPLOYEE_FIELDS):
            assignment = _assignment(edge, project_id)
            if assignment is None:
                issues[IssueCode.MALFORMED_PROPERTIES] += 1
            else:
                assignments.append(assignment)
    if not seen_assignment:
        issues[IssueCode.MISSING_ASSIGNMENT] += 1
    if manager and not any(item.employee == manager.employee for item in assignments):
        issues[IssueCode.MISSING_MANAGER_ASSIGNMENT] += 1
    assignments.sort(key=lambda item: item.employee.employee_id)
    return ProjectStaffingResult(
        lookup, project, owner, manager, tuple(assignments[:_RESULT_LIMIT]),
        _summarize(issues), len(assignments) > _RESULT_LIMIT,
    )


def get_project_staffing(session: Session, project_id: str) -> ProjectStaffingResult:
    """Read project ownership, management, and recorded assignments by exact ID."""
    _validate_id(project_id, "project_id")
    return _read(session, "Project staffing retrieval", lambda tx: _project_staffing(tx, project_id))


def _management_chain(tx: ManagedTransaction, employee_id: str) -> ManagementChainResult:
    lookup, node = _anchor(tx, _EMPLOYEE_ANCHOR, employee_id, "Employee")
    if node is None:
        return ManagementChainResult(lookup)
    if not all(_text(node[field]) for field in _EMPLOYEE_FIELDS):
        return ManagementChainResult(LookupStatus.MALFORMED_ANCHOR)

    start = current = _employee(node)
    token = node["token"]
    visited = {token}
    hops: list[ManagementHop] = []
    while True:
        next_rows = list(tx.run(_REPORTS_TO, token=token))
        if current.job_title == "CEO":
            termination = ChainTermination.CEO_HAS_MANAGER if next_rows else ChainTermination.REACHED_CEO
            break
        if len(next_rows) != 1:
            termination = ChainTermination.AMBIGUOUS_MANAGER if next_rows else ChainTermination.MISSING_MANAGER
            break

        manager_node = next_rows[0]["node"]
        issue = _endpoint_issue(manager_node, "Employee", *_EMPLOYEE_FIELDS)
        if issue == IssueCode.AMBIGUOUS_IDENTITY:
            termination = ChainTermination.AMBIGUOUS_IDENTITY
            break
        if issue is not None:
            termination = ChainTermination.MALFORMED_MANAGER
            break
        token = manager_node["token"]
        if token in visited:
            termination = ChainTermination.CYCLE
            break
        if len(hops) == _MANAGEMENT_DEPTH:
            termination = ChainTermination.DEPTH_LIMIT
            break
        manager = _employee(manager_node)
        hops.append(ManagementHop(
            manager, _edge("Employee", current.employee_id, "REPORTS_TO", "Employee", manager.employee_id),
        ))
        visited.add(token)
        current = manager

    return ManagementChainResult(lookup, start, tuple(hops), termination)


def get_management_chain(session: Session, employee_id: str) -> ManagementChainResult:
    """Follow the unambiguous prefix of an employee's reporting chain."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Management chain retrieval", lambda tx: _management_chain(tx, employee_id))


def _proficiency(value: object) -> Proficiency | None:
    if isinstance(value, str) and value in _PROFICIENCY_RANK:
        return Proficiency(value)
    return None


def _skill_requirements(
    rows: list[_Fields], project_id: str, issues: Counter[IssueCode],
) -> dict[str, SkillRequirement]:
    edge_counts = Counter(row["skill"]["token"] for row in rows)
    duplicate_count = sum(count > 1 for count in edge_counts.values())
    if duplicate_count:
        issues[IssueCode.DUPLICATE_EDGE] += duplicate_count
    requirements = {}
    for row in rows:
        skill = row["skill"]
        issue = _endpoint_issue(skill, "Skill", "name")
        level = _proficiency(row["proficiency"])
        if issue is not None:
            issues[issue] += 1
        if level is None:
            issues[IssueCode.MALFORMED_PROPERTIES] += 1
        if issue is None and level is not None and edge_counts[skill["token"]] == 1:
            requirements[skill["token"]] = SkillRequirement(
                skill["id"], skill["name"], level,
                _edge("Project", project_id, "REQUIRES_SKILL", "Skill", skill["id"]),
            )
    return dict(sorted(requirements.items(), key=lambda item: item[1].skill_id))


def _skill_candidates(
    tx: ManagedTransaction, requirements: dict[str, SkillRequirement], issues: Counter[IssueCode],
) -> Iterator[SkillCoverageCandidate]:
    for row in tx.run(_SKILL_CANDIDATES, skill_tokens=list(requirements)):
        employee = row["employee"]
        issue = _endpoint_issue(employee, "Employee", *_EMPLOYEE_FIELDS)
        if issue is not None:
            issues[issue] += 1
        status = employee["employment_status"]
        if status not in tuple(EmploymentStatus):
            issues[IssueCode.MALFORMED_PROPERTIES] += 1

        levels = {}
        for skill in row["skills"]:
            if skill["edge_count"] != 1:
                issues[IssueCode.DUPLICATE_EDGE] += 1
                continue
            level = _proficiency(skill["proficiency"])
            if level is None:
                issues[IssueCode.MALFORMED_PROPERTIES] += 1
                continue
            requirement = requirements[skill["token"]]
            if _PROFICIENCY_RANK[level] >= _PROFICIENCY_RANK[requirement.required_proficiency]:
                levels[skill["token"]] = level

        if issue is None and status == EmploymentStatus.ACTIVE and len(levels) == len(requirements):
            yield SkillCoverageCandidate(_employee(employee), tuple(
                SkillCoverageEvidence(
                    requirement, levels[token],
                    _edge("Employee", employee["id"], "HAS_SKILL", "Skill", requirement.skill_id),
                )
                for token, requirement in requirements.items()
            ))


def _recorded_skill_coverage(tx: ManagedTransaction, project_id: str) -> RecordedSkillCoverageResult:
    lookup, project, token = _project_anchor(tx, project_id)
    if project is None or token is None:
        return RecordedSkillCoverageResult(lookup)

    rows = list(tx.run(_REQUIREMENTS, token=token, edge_limit=_REQUIREMENT_LIMIT + 1))
    if len(rows) > _REQUIREMENT_LIMIT:
        return RecordedSkillCoverageResult(lookup, project, CoverageAssessment.REQUIREMENT_LIMIT)
    if not rows:
        return RecordedSkillCoverageResult(
            lookup, project, CoverageAssessment.INDETERMINATE,
            issues=(DataIssue(IssueCode.MISSING_REQUIREMENTS, 1),),
        )

    issues: Counter[IssueCode] = Counter()
    requirements = _skill_requirements(rows, project_id, issues)
    if issues:
        return RecordedSkillCoverageResult(lookup, project, CoverageAssessment.INDETERMINATE, issues=_summarize(issues))

    candidates = nsmallest(
        _RESULT_LIMIT + 1, _skill_candidates(tx, requirements, issues), key=lambda candidate: candidate.employee.employee_id,
    )
    return RecordedSkillCoverageResult(
        lookup, project, CoverageAssessment.ASSESSED, tuple(requirements.values()),
        tuple(candidates[:_RESULT_LIMIT]), _summarize(issues), len(candidates) > _RESULT_LIMIT,
    )


def get_recorded_skill_coverage(session: Session, project_id: str) -> RecordedSkillCoverageResult:
    """Assess recorded skills of active employees against all project requirements."""
    _validate_id(project_id, "project_id")
    return _read(session, "Recorded skill coverage retrieval", lambda tx: _recorded_skill_coverage(tx, project_id))
