"""Read the enterprise graph through predefined, parameterized operations."""

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from heapq import nsmallest
from math import isfinite
from typing import Any, Literal, TypeVar
from unicodedata import category, normalize

from neo4j import ManagedTransaction, Session, unit_of_work
from neo4j.exceptions import DriverError, Neo4jError, ReadServiceUnavailable, SessionExpired, UnsupportedServerProduct

from graphrag.retrieval_models import (
    ChainTermination,
    CoverageAssessment,
    DataIssue,
    DepartmentLeader,
    DepartmentMember,
    DepartmentOffice,
    DepartmentOrganizationResult,
    DepartmentProject,
    DepartmentSummary,
    DirectReport,
    DirectReportsResult,
    EdgeEvidence,
    EmployeeBaseOffice,
    EmployeeDepartment,
    EmployeeOrganizationResult,
    EmployeeProjectAssignment,
    EmployeeProjectsResult,
    EmployeeSkill,
    EmployeeSkillsResult,
    EmployeeSummary,
    EmployeeTechnologiesResult,
    EmployeeTechnology,
    EntityCandidate,
    EntityIdentity,
    EntityMatchBasis,
    EntityResolutionResult,
    EntityResolutionStatus,
    EntitySuggestionsResult,
    EntitySuggestionsStatus,
    IssueCode,
    LookupStatus,
    ManagementChainResult,
    ManagementHop,
    OfficeSummary,
    ProjectAssignment,
    ProjectClient,
    ProjectContextResult,
    ProjectDependenciesResult,
    ProjectDependency,
    ProjectDetails,
    ProjectManagement,
    ProjectOwnership,
    ProjectStaffingResult,
    ProjectSummary,
    ProjectTechnology,
    RecordedSkillCoverageResult,
    SkillCoverageCandidate,
    SkillCoverageEvidence,
    SkillRequirement,
)
from graphrag.synthetic_data.graph_mapping import ENTITY_ID_FIELDS, _MAX_GRAPH_ID_UTF8_BYTES, _validate_graph_id
from graphrag.synthetic_data.schema import (
    EmploymentStatus, EntityType, Proficiency, ProjectPriority, ProjectStatus, RelationshipType,
)

_RESULT_LIMIT = 100
_MANAGEMENT_DEPTH = 16
_REQUIREMENT_LIMIT = 50
_TRANSACTION_TIMEOUT = 5.0
_NAME_SEARCH_LIMIT = 1_000
_NAME_CANDIDATE_LIMIT = 10
_NAME_INPUT_BYTES = 512
_NAME_PROPERTY_CODE_POINTS = 1_024
# Unicode White_Space, as defined in the Unicode Character Database's PropList.txt.
_NAME_WHITESPACE = frozenset(
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_NAME_WHITESPACE_TRANSLATION = dict.fromkeys(map(ord, _NAME_WHITESPACE), " ")
_PROFICIENCY_RANK = {
    Proficiency.BEGINNER: 0,
    Proficiency.INTERMEDIATE: 1,
    Proficiency.ADVANCED: 2,
    Proficiency.EXPERT: 3,
}
_T = TypeVar("_T")
_Fields = Mapping[str, Any]
_ResolutionEntityType = Literal["Employee", "Project"]


class RetrievalErrorCategory(StrEnum):
    NON_RECOVERABLE = "non_recoverable"
    RECOVERABLE_READ = "recoverable_read"


class RetrievalError(RuntimeError):
    """A managed retrieval transaction failed."""

    def __init__(
        self, *args: object, category: RetrievalErrorCategory = RetrievalErrorCategory.NON_RECOVERABLE,
    ) -> None:
        super().__init__(*args)
        self.category = category


def _read(session: Session, operation: str, work: Callable[[ManagedTransaction], _T]) -> _T:
    try:
        return session.execute_read(unit_of_work(timeout=_TRANSACTION_TIMEOUT)(work))
    except (DriverError, Neo4jError, UnsupportedServerProduct) as error:
        failure_category = RetrievalErrorCategory.NON_RECOVERABLE
        if isinstance(error, (DriverError, Neo4jError)) and error.is_retryable() and (
            type(error) in (SessionExpired, ReadServiceUnavailable)
            or isinstance(error, Neo4jError) and error.code in (
                "Neo.TransientError.General.DatabaseUnavailable",
                "Neo.TransientError.Transaction.DeadlockDetected",
            )
        ):
            failure_category = RetrievalErrorCategory.RECOVERABLE_READ
    # Raise outside the handler so a public error does not retain driver details.
    raise RetrievalError(f"{operation} failed (database)", category=failure_category)


def _validate_id(value: object, field: str) -> None:
    _validate_graph_id(value, field)
    if value == "":
        raise ValueError(f"{field} must not be empty")


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _string_property(expression: str) -> str:
    """Project a stored string or null from a module-defined property reference."""
    return f"CASE WHEN {expression} IS :: STRING NOT NULL THEN {expression} END"


def _number_property(expression: str) -> str:
    return (
        f"CASE WHEN {expression} IS :: INTEGER NOT NULL "
        f"OR {expression} IS :: FLOAT NOT NULL THEN {expression} END"
    )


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
_OFFICE_FIELDS = ("name", "city", "country")
def _project_anchor_query(*, context: bool = False) -> str:
    fields = [f"{field}: {_string_property(f'node.{field}')}" for field in ("name", "status")]
    if context:
        fields.extend(f"{field}: {_string_property(f'node.{field}')}" for field in ("description", "priority"))
        fields.extend(
            f"{field}: CASE WHEN node.{field} IS :: DATE NOT NULL THEN toString(node.{field}) END"
            for field in ("start_date", "end_date")
        )
    return (
        f"MATCH (node:Project {{{ENTITY_ID_FIELDS['Project']}: $id}}) "
        "RETURN {token: elementId(node), labels: labels(node), "
        f"id: {_string_property('node.project_id')}, "
        f"{', '.join(fields)}}} AS node LIMIT 2"
    )


_PROJECT_ANCHOR = _project_anchor_query()
_PROJECT_CONTEXT_ANCHOR = _project_anchor_query(context=True)
_EMPLOYEE_ANCHOR = (
    f"MATCH (node:Employee {{{ENTITY_ID_FIELDS['Employee']}: $id}}) "
    "RETURN {token: elementId(node), labels: labels(node), "
    f"id: {_string_property('node.employee_id')}, "
    + ", ".join(f"{field}: {_string_property(f'node.{field}')}" for field in _EMPLOYEE_FIELDS)
    + "} AS node LIMIT 2"
)
_DEPARTMENT_ANCHOR = (
    f"MATCH (node:Department {{{ENTITY_ID_FIELDS['Department']}: $id}}) "
    "RETURN {token: elementId(node), labels: labels(node), "
    f"id: {_string_property('node.department_id')}, "
    f"name: {_string_property('node.name')}}} AS node LIMIT 2"
)


_NAME_FIELDS = {"Employee": ("first_name", "last_name"), "Project": ("name",)}


def _name_scan_query(label: _ResolutionEntityType, *, scoped: bool = False) -> str:
    name_fields = _NAME_FIELDS[label]
    fields = (*name_fields, "job_title" if label == "Employee" else "status")
    guarded = ", ".join(
        f"{_string_property(f'node.{field}')} AS {field}"
        for field in (ENTITY_ID_FIELDS[label], *fields)
    )
    limit = _NAME_PROPERTY_CODE_POINTS
    names = ", ".join(f"{field}: CASE WHEN size({field}) <= {limit} THEN {field} END" for field in name_fields)
    readable = " AND ".join(f"{field} IS NOT NULL" for field in name_fields)
    oversized = " OR ".join(f"size({field}) > {limit}" for field in name_fields)
    if label == "Employee":
        summary = (
            f"job_title: CASE WHEN size(job_title) <= {limit} THEN job_title END, "
            f"title_overflow: coalesce(size(job_title) > {limit}, false)"
        )
    else:
        statuses = ", ".join(repr(status.value) for status in ProjectStatus)
        summary = f"status: CASE WHEN status IN [{statuses}] THEN status END"
    identifier = ENTITY_ID_FIELDS[label]
    population = f"WHERE node.{identifier} IN $eligible " if scoped else ""
    if scoped and label == "Project":
        population += "AND node.status IN ['active', 'planned'] "
        # Check identity across all statuses without putting inactive peers in the name scan.
        guarded += (
            f", EXISTS {{ MATCH (peer:Project {{{identifier}: node.{identifier}}}) "
            "WHERE peer <> node } AS duplicate"
        )
        summary += ", duplicate: duplicate"
    return (
        f"MATCH (node:{label}) {population}WITH node LIMIT $row_limit "
        f"WITH size(labels(node)) = 1 AS labels_ok, {guarded} "
        f"RETURN {{id: CASE WHEN size({identifier}) <= {_MAX_GRAPH_ID_UTF8_BYTES} THEN {identifier} END, "
        f"labels_ok: labels_ok, {names}, name_overflow: {readable} AND ({oversized}), {summary}}} AS node"
    )


_NAME_SCAN_QUERIES = {
    "Employee": _name_scan_query("Employee"),
    "Project": _name_scan_query("Project"),
}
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


_ASSIGNMENT_PROPERTIES = (
    f"{_string_property('edge.role')} AS role, "
    f"{_number_property('edge.allocation_percentage')} AS allocation, "
    "CASE WHEN edge.start_date IS :: DATE NOT NULL THEN toString(edge.start_date) END AS start_date, "
    "CASE WHEN edge.end_date IS :: DATE NOT NULL THEN toString(edge.end_date) END AS end_date"
)


def _staffing_query(
    kind: RelationshipType, label: EntityType, fields: tuple[str, ...], *, assignment: bool = False
) -> str:
    endpoint = _node_projection("endpoint", label, *fields)
    properties = f", {_ASSIGNMENT_PROPERTIES}" if assignment else ""
    selected_edge = ", head(collect(relationship)) AS edge" if assignment else ""
    return (
        f"MATCH (endpoint)-[relationship:{kind}]->(project) WHERE elementId(project) = $token "
        f"WITH endpoint, count(relationship) AS edge_count{selected_edge} "
        f"RETURN {endpoint} AS endpoint, edge_count{properties}"
    )


_OWNERS = _staffing_query("OWNS", "Department", ("name",))
_MANAGERS = _staffing_query("MANAGES", "Employee", _EMPLOYEE_FIELDS)
_ASSIGNMENTS = _staffing_query("WORKS_ON", "Employee", _EMPLOYEE_FIELDS, assignment=True)


def _employee_relationship_query(
    kind: RelationshipType, label: EntityType, fields: tuple[str, ...], properties: str,
) -> str:
    endpoint = _node_projection("endpoint", label, *fields)
    return (
        f"MATCH (employee)-[relationship:{kind}]->(endpoint) WHERE elementId(employee) = $token "
        "WITH endpoint, count(relationship) AS edge_count, head(collect(relationship)) AS selected "
        "WITH endpoint, edge_count, CASE WHEN edge_count = 1 THEN selected END AS edge "
        f"RETURN {endpoint} AS endpoint, edge_count, {properties}"
    )


_EMPLOYEE_PROJECTS = _employee_relationship_query(
    "WORKS_ON", "Project", ("name", "status"), _ASSIGNMENT_PROPERTIES,
)
_CATALOG_FIELDS = ("name", "category")
_EXPERIENCE_PROPERTY = f"{_number_property('edge.years_experience')} AS years_experience"
_EMPLOYEE_SKILLS = _employee_relationship_query(
    "HAS_SKILL", "Skill", _CATALOG_FIELDS,
    f"{_string_property('edge.proficiency')} AS proficiency, {_EXPERIENCE_PROPERTY}",
)
_EMPLOYEE_TECHNOLOGIES = _employee_relationship_query(
    "HAS_EXPERIENCE_WITH", "Technology", _CATALOG_FIELDS, _EXPERIENCE_PROPERTY,
)


def _organization_query(
    pattern: str, label: EntityType, fields: tuple[str, ...], *, competing_pattern: str | None = None,
) -> str:
    competing = (
        f", EXISTS {{ MATCH {competing_pattern} WHERE other <> anchor }} AS competing"
        if competing_pattern is not None else ""
    )
    return (
        f"MATCH {pattern} WHERE elementId(anchor) = $token "
        "WITH anchor, endpoint, count(relationship) AS edge_count "
        f"RETURN {_node_projection('endpoint', label, *fields)} AS endpoint, edge_count{competing}"
    )


_DIRECT_REPORTS = _organization_query(
    "(endpoint)-[relationship:REPORTS_TO]->(anchor)", "Employee", _EMPLOYEE_FIELDS,
    competing_pattern="(endpoint)-[:REPORTS_TO]->(other)",
)
_EMPLOYEE_DEPARTMENT = _organization_query("(anchor)-[relationship:WORKS_IN]->(endpoint)", "Department", ("name",))
_EMPLOYEE_BASE_OFFICE = _organization_query("(anchor)-[relationship:BASED_AT]->(endpoint)", "Office", _OFFICE_FIELDS)
_DEPARTMENT_LEADER = _organization_query("(endpoint)-[relationship:LEADS]->(anchor)", "Employee", _EMPLOYEE_FIELDS)
_DEPARTMENT_MEMBERS = _organization_query(
    "(endpoint)-[relationship:WORKS_IN]->(anchor)", "Employee", _EMPLOYEE_FIELDS,
    competing_pattern="(endpoint)-[:WORKS_IN]->(other)",
)
_DEPARTMENT_OFFICES = _organization_query("(anchor)-[relationship:LOCATED_AT]->(endpoint)", "Office", _OFFICE_FIELDS)
_DEPARTMENT_PROJECTS = _organization_query(
    "(anchor)-[relationship:OWNS]->(endpoint)", "Project", ("name", "status"),
    competing_pattern="(other)-[:OWNS]->(endpoint)",
)
_PROJECT_FIELDS = ("name", "status")
_CLIENT_FIELDS = ("name", "industry", "country")
_TECHNOLOGY_FIELDS = ("name", "category")
_PREREQUISITES = _organization_query("(anchor)-[relationship:DEPENDS_ON]->(endpoint)", "Project", _PROJECT_FIELDS)
_DEPENDENTS = _organization_query("(endpoint)-[relationship:DEPENDS_ON]->(anchor)", "Project", _PROJECT_FIELDS)
_PROJECT_CLIENTS = _organization_query(
    "(anchor)-[relationship:DELIVERED_FOR]->(endpoint)", "Client", _CLIENT_FIELDS,
)
_PROJECT_TECHNOLOGIES = _organization_query(
    "(anchor)-[relationship:USES_TECHNOLOGY]->(endpoint)", "Technology", _TECHNOLOGY_FIELDS,
)
_PROJECT_REQUIREMENTS = (
    "MATCH (anchor)-[relationship:REQUIRES_SKILL]->(endpoint) WHERE elementId(anchor) = $token "
    "WITH endpoint, count(relationship) AS edge_count, "
    f"min({_string_property('relationship.required_proficiency')}) AS proficiency "
    f"RETURN {_node_projection('endpoint', 'Skill', 'name')} AS endpoint, edge_count, proficiency"
)


def _anchor(
    tx: ManagedTransaction, query: str, identifier: str, label: EntityType,
) -> tuple[LookupStatus, _Fields | None]:
    records = list(tx.run(query, id=identifier))
    if not records:
        return LookupStatus.NOT_FOUND, None
    if len(records) != 1:
        return LookupStatus.AMBIGUOUS_ANCHOR, None
    node = records[0]["node"]
    if node["labels"] != [label] or node.get("id") != identifier:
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
    if issue is None and label == "Project" and "status" in fields and node["status"] not in tuple(ProjectStatus):
        return IssueCode.MALFORMED_PROPERTIES
    return issue


def _employee(node: _Fields) -> EmployeeSummary:
    return EmployeeSummary(node["id"], node["first_name"], node["last_name"], node["job_title"])


def _employee_anchor(
    tx: ManagedTransaction, employee_id: str,
) -> tuple[LookupStatus, EmployeeSummary | None, str | None]:
    lookup, node = _anchor(tx, _EMPLOYEE_ANCHOR, employee_id, "Employee")
    if node is None:
        return lookup, None, None
    if not all(_text(node[field]) for field in _EMPLOYEE_FIELDS):
        return LookupStatus.MALFORMED_ANCHOR, None, None
    return lookup, _employee(node), node["token"]


def _edge(
    source_label: EntityType, source_id: str, kind: RelationshipType,
    target_label: EntityType, target_id: str,
) -> EdgeEvidence:
    return EdgeEvidence(EntityIdentity(source_label, source_id), kind, EntityIdentity(target_label, target_id))


def _summarize(issues: Counter[IssueCode]) -> tuple[DataIssue, ...]:
    return tuple(DataIssue(code, count) for code, count in sorted(issues.items()))


def _resolution_summary(
    node: _Fields, entity_type: _ResolutionEntityType, identifier: str,
) -> EmployeeSummary | ProjectSummary | None:
    if entity_type == "Project":
        return _project_summary(node, identifier)
    if all(_text(node[field]) for field in _EMPLOYEE_FIELDS):
        return _employee(node)
    return None


def _resolve_exact_id(
    tx: ManagedTransaction, entity_type: _ResolutionEntityType, identifier: str,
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

    summary = _resolution_summary(node, entity_type, identifier)
    if summary is None:
        return EntityResolutionResult(
            EntityResolutionStatus.INDETERMINATE,
            issues=(DataIssue(IssueCode.MALFORMED_PROPERTIES, 1),),
        )

    candidate = EntityCandidate(EntityIdentity(entity_type, identifier), summary, EntityMatchBasis.EXACT_ID)
    return EntityResolutionResult(EntityResolutionStatus.FOUND, (candidate,))


def _validate_resolution_type(entity_type: object) -> None:
    if not isinstance(entity_type, str) or entity_type not in ("Employee", "Project"):
        raise ValueError("unsupported entity type")


def _name_tokens(name: str) -> tuple[str, ...]:
    words = name.translate(_NAME_WHITESPACE_TRANSLATION).split(" ")
    return tuple(normalize("NFC", normalize("NFC", word).casefold()) for word in words if word)


def _validate_name(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ValueError("name must be a string")
    # Each valid UTF-8 code point takes at least one byte.
    if str.__len__(value) > _NAME_INPUT_BYTES:
        raise ValueError(f"name exceeds the {_NAME_INPUT_BYTES}-byte UTF-8 limit")
    value = str.__str__(value)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("name must be valid UTF-8") from None
    if size > _NAME_INPUT_BYTES:
        raise ValueError(f"name exceeds the {_NAME_INPUT_BYTES}-byte UTF-8 limit")
    if any(category(char) == "Cc" and char not in _NAME_WHITESPACE for char in value):
        raise ValueError("name must not contain non-whitespace control characters")
    tokens = _name_tokens(value)
    if not tokens:
        raise ValueError("name must not be blank")
    return tokens


def _matches_token_prefix(name: tuple[str, ...], query: tuple[str, ...]) -> bool:
    preceding = query[:-1]
    prefix_index = len(preceding)
    return any(
        name[start:start + prefix_index] == preceding
        and name[start + prefix_index].startswith(query[-1])
        for start in range(len(name) - prefix_index)
    )


@dataclass(frozen=True)
class _NameMatches:
    candidates: tuple[EntityCandidate, ...]
    issues: tuple[DataIssue, ...]
    truncated: bool


def _name_scan_id(row: _Fields) -> str | None:
    identifier = row["id"]
    try:
        _validate_id(identifier, "stored business ID")
    except ValueError:
        return None
    return identifier


def _find_name_matches(
    tx: ManagedTransaction, entity_type: _ResolutionEntityType, query: tuple[str, ...], *, partial: bool, eligible: frozenset[str] | None = None,
) -> _NameMatches | None:
    if eligible is None:
        records = tx.run(_NAME_SCAN_QUERIES[entity_type], row_limit=_NAME_SEARCH_LIMIT + 1)
    else:
        records = tx.run(_name_scan_query(entity_type, scoped=True),
                         eligible=sorted(eligible), row_limit=_NAME_SEARCH_LIMIT + 1)
    rows = [record["node"] for record in records]
    if len(rows) > _NAME_SEARCH_LIMIT:
        return None

    # Count before matching names so an unreadable or nonmatching duplicate still blocks its identity.
    identifiers = [_name_scan_id(row) for row in rows]
    identity_counts = Counter(identifier for identifier in identifiers if identifier is not None)
    duplicate_ids: set[str] = set()
    overflow_ids: set[str | None] = set()
    issues: Counter[IssueCode] = Counter()
    ranked: list[tuple[str, EntityMatchBasis, EmployeeSummary | ProjectSummary | None]] = []
    name_fields = _NAME_FIELDS[entity_type]
    for row, identifier in zip(rows, identifiers, strict=True):
        if row["name_overflow"]:
            overflow_ids.add(identifier)
            continue
        name_parts = tuple(row[field] for field in name_fields)
        if not all(isinstance(part, str) for part in name_parts):
            continue
        tokens = _name_tokens(" ".join(name_parts))
        full_match = tokens == query
        if not full_match and not (partial and _matches_token_prefix(tokens, query)):
            continue

        if identifier is None:
            issues[IssueCode.MALFORMED_ENDPOINT] += 1
            continue
        if identity_counts[identifier] > 1 or row.get("duplicate", False):
            duplicate_ids.add(identifier)
            continue
        if eligible is not None and entity_type == "Project" and row["status"] not in ("active", "planned"):
            continue
        if not row["labels_ok"]:
            issues[IssueCode.MALFORMED_ENDPOINT] += 1
            continue
        if any(all(char in _NAME_WHITESPACE for char in part) for part in name_parts):
            issues[IssueCode.MALFORMED_PROPERTIES] += 1
            continue

        title_overflow = entity_type == "Employee" and row["title_overflow"]
        summary = None if title_overflow else _resolution_summary(row, entity_type, identifier)
        if summary is None and not title_overflow:
            issues[IssueCode.MALFORMED_PROPERTIES] += 1
            continue
        basis = EntityMatchBasis.NORMALIZED_FULL_NAME if full_match else EntityMatchBasis.TOKEN_PREFIX
        ranked.append((identifier, basis, summary))

    # A confirmed match has already accounted for every row in that duplicate group.
    if overflow_ids.difference(duplicate_ids):
        return None
    if duplicate_ids:
        issues[IssueCode.AMBIGUOUS_IDENTITY] = len(duplicate_ids)
    ranked.sort(key=lambda match: (match[1] != EntityMatchBasis.NORMALIZED_FULL_NAME, match[0]))
    candidates = []
    for identifier, basis, summary in ranked[:_NAME_CANDIDATE_LIMIT]:
        if summary is None:
            return None
        candidates.append(EntityCandidate(EntityIdentity(entity_type, identifier), summary, basis))
    return _NameMatches(
        tuple(candidates), _summarize(issues), len(ranked) > _NAME_CANDIDATE_LIMIT,
    )


def _resolve_full_name(
    tx: ManagedTransaction, entity_type: _ResolutionEntityType, query: tuple[str, ...],
    *, eligible: frozenset[str] | None = None,
) -> EntityResolutionResult:
    matches = _find_name_matches(tx, entity_type, query, partial=False, eligible=eligible)
    if matches is None:
        return EntityResolutionResult(EntityResolutionStatus.SEARCH_LIMIT)
    if len(matches.candidates) > 1:
        status = EntityResolutionStatus.AMBIGUOUS
    elif matches.issues:
        status = EntityResolutionStatus.INDETERMINATE
    elif matches.candidates:
        status = EntityResolutionStatus.FOUND
    else:
        status = EntityResolutionStatus.NOT_FOUND
    return EntityResolutionResult(status, matches.candidates, matches.issues, matches.truncated)


def _suggest_by_name(
    tx: ManagedTransaction, entity_type: _ResolutionEntityType, query: tuple[str, ...],
    *, eligible: frozenset[str] | None = None,
) -> EntitySuggestionsResult:
    matches = _find_name_matches(tx, entity_type, query, partial=True, eligible=eligible)
    if matches is None:
        return EntitySuggestionsResult(EntitySuggestionsStatus.SEARCH_LIMIT)
    if matches.candidates:
        status = EntitySuggestionsStatus.SUGGESTIONS
    elif matches.issues:
        status = EntitySuggestionsStatus.INDETERMINATE
    else:
        status = EntitySuggestionsStatus.NOT_FOUND
    return EntitySuggestionsResult(status, matches.candidates, matches.issues, matches.truncated)


def resolve_entity(
    session: Session, entity_type: _ResolutionEntityType, value: str, *, match_by: Literal["id", "full_name"],
) -> EntityResolutionResult:
    """Resolve an employee or project by exact business ID or normalized full name."""
    _validate_resolution_type(entity_type)
    if not isinstance(match_by, str) or match_by not in ("id", "full_name"):
        raise ValueError("unsupported entity matching mode")
    if match_by == "id":
        _validate_id(value, "business ID")
        return _read(session, "Entity resolution", lambda tx: _resolve_exact_id(tx, entity_type, value))
    query = _validate_name(value)
    return _read(session, "Entity resolution", lambda tx: _resolve_full_name(tx, entity_type, query))


def suggest_entities(session: Session, entity_type: _ResolutionEntityType, text: str) -> EntitySuggestionsResult:
    """Suggest employee or project names for explicit user selection."""
    _validate_resolution_type(entity_type)
    query = _validate_name(text)
    if sum(map(len, query)) < 2:
        raise ValueError("name suggestions require at least two non-whitespace characters")
    return _read(session, "Entity suggestions", lambda tx: _suggest_by_name(tx, entity_type, query))


@dataclass(frozen=True)
class _GroupedEdge:
    endpoint: _Fields
    properties: _Fields
    count: int


def _grouped_edges(tx: ManagedTransaction, query: str, token: str) -> Iterator[_GroupedEdge]:
    for record in tx.run(query, token=token):
        yield _GroupedEdge(record["endpoint"], record, record["edge_count"])


def _checked_endpoint(
    edge: _GroupedEdge, label: EntityType, issues: Counter[IssueCode], *fields: str,
) -> bool:
    issue = _endpoint_issue(edge.endpoint, label, *fields)
    if issue is not None:
        issues[issue] += 1
    if edge.count != 1:
        issues[IssueCode.DUPLICATE_EDGE] += 1
    competing = edge.properties.get("competing", False)
    if competing:
        issues[IssueCode.CONFLICTING_EDGES] += 1
    return issue is None and edge.count == 1 and not competing


def _single_endpoint(
    edges: Iterable[_GroupedEdge], label: EntityType, missing: IssueCode,
    issues: Counter[IssueCode], *fields: str, rejected: set[str], collection: str,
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
    if endpoint_count and (endpoint_count > 1 or selected is None):
        rejected.add(collection)
    return selected if endpoint_count == 1 else None


def _assignment_properties(properties: _Fields) -> tuple[str, float, date, date] | None:
    role = properties["role"]
    allocation = properties["allocation"]
    if not (
        _text(role)
        and type(allocation) in (int, float)
        and isfinite(allocation)
        and 0 < allocation <= 100
    ):
        return None
    try:
        start = date.fromisoformat(properties["start_date"])
        end = date.fromisoformat(properties["end_date"])
    except (TypeError, ValueError):
        return None
    if start > end:
        return None
    return role, float(allocation), start, end


def _assignment(edge: _GroupedEdge, project_id: str) -> ProjectAssignment | None:
    properties = _assignment_properties(edge.properties)
    if properties is None:
        return None
    employee = _employee(edge.endpoint)
    return ProjectAssignment(
        employee, *properties,
        _edge("Employee", employee.employee_id, "WORKS_ON", "Project", project_id),
    )


# Private collection selectors run before ranking. Local reads retain all valid facts.
_Include = Callable[[str, str], bool]


def _all_items(collection: str, identifier: str) -> bool:
    return True


def _project_staffing(
    tx: ManagedTransaction, project_id: str, *, include: _Include = _all_items, on_date: date | None = None,
) -> ProjectStaffingResult:
    lookup, project, token = _project_anchor(tx, project_id)
    if project is None or token is None:
        return ProjectStaffingResult(lookup)

    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()
    owner = _project_owner(tx, project_id, token, issues, rejected)
    manager_node = _single_endpoint(
        _grouped_edges(tx, _MANAGERS, token), "Employee", IssueCode.MISSING_MANAGER, issues, *_EMPLOYEE_FIELDS,
        rejected=rejected, collection="manager",
    )
    manager = None
    if manager_node is not None:
        manager = ProjectManagement(
            _employee(manager_node), _edge("Employee", manager_node["id"], "MANAGES", "Project", project_id),
        )

    seen_assignment = manager_assigned = False

    def eligible_assignments():
        nonlocal seen_assignment, manager_assigned
        for edge in _grouped_edges(tx, _ASSIGNMENTS, token):
            seen_assignment = True
            if not _checked_endpoint(edge, "Employee", issues, *_EMPLOYEE_FIELDS):
                rejected.add("assignments")
                continue
            assignment = _assignment(edge, project_id)
            if assignment is None:
                issues[IssueCode.MALFORMED_PROPERTIES] += 1
                rejected.add("assignments")
            elif (include("assignments", assignment.employee.employee_id)
                  and (on_date is None or assignment.start_date <= on_date <= assignment.end_date)):
                if manager and assignment.employee == manager.employee:
                    manager_assigned = True
                yield assignment

    assignments = nsmallest(_RESULT_LIMIT + 1, eligible_assignments(), key=lambda item: item.employee.employee_id)
    if not seen_assignment:
        issues[IssueCode.MISSING_ASSIGNMENT] += 1
    if manager and not manager_assigned:
        issues[IssueCode.MISSING_MANAGER_ASSIGNMENT] += 1
    return ProjectStaffingResult(
        lookup, project, owner, manager, tuple(assignments[:_RESULT_LIMIT]),
        _summarize(issues), len(assignments) > _RESULT_LIMIT,
        rejected_collections=frozenset(rejected),
    )


def _project_owner(
    tx: ManagedTransaction, project_id: str, token: str, issues: Counter[IssueCode], rejected: set[str],
) -> ProjectOwnership | None:
    node = _single_endpoint(
        _grouped_edges(tx, _OWNERS, token), "Department", IssueCode.MISSING_OWNER, issues, "name",
        rejected=rejected, collection="owner",
    )
    if node is None:
        return None
    return ProjectOwnership(
        DepartmentSummary(node["id"], node["name"]),
        _edge("Department", node["id"], "OWNS", "Project", project_id),
    )


def get_project_staffing(session: Session, project_id: str) -> ProjectStaffingResult:
    """Read project ownership, management, and recorded assignments by exact ID."""
    _validate_id(project_id, "project_id")
    return _read(session, "Project staffing retrieval", lambda tx: _project_staffing(tx, project_id))


def _dependency_items(
    tx: ManagedTransaction, project_id: str, token: str, issues: Counter[IssueCode],
    rejected: set[str], *, incoming: bool, include: _Include, current_only: bool,
) -> Iterator[ProjectDependency]:
    query = _DEPENDENTS if incoming else _PREREQUISITES
    for edge in _grouped_edges(tx, query, token):
        node = edge.endpoint
        if node["token"] == token:
            rejected.update(("prerequisites", "dependents"))
            if not incoming:
                issues[IssueCode.INVALID_DEPENDENCY_EDGE] += 1
                _checked_endpoint(edge, "Project", issues, *_PROJECT_FIELDS)
            continue
        if not _checked_endpoint(edge, "Project", issues, *_PROJECT_FIELDS):
            rejected.add("dependents" if incoming else "prerequisites")
            continue
        neighbor = ProjectSummary(node["id"], node["name"], ProjectStatus(node["status"]))
        if current_only and neighbor.status not in (ProjectStatus.ACTIVE, ProjectStatus.PLANNED):
            continue
        source, target = (neighbor.project_id, project_id) if incoming else (project_id, neighbor.project_id)
        if not include("dependents" if incoming else "prerequisites", neighbor.project_id):
            continue
        yield ProjectDependency(neighbor, _edge("Project", source, "DEPENDS_ON", "Project", target))


def _project_dependencies(
    tx: ManagedTransaction, project_id: str, *, include: _Include = _all_items, current_only: bool = False,
) -> ProjectDependenciesResult:
    lookup, project, token = _project_anchor(tx, project_id)
    if project is None or token is None:
        return ProjectDependenciesResult(lookup)

    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()
    prerequisites = nsmallest(
        _RESULT_LIMIT + 1, _dependency_items(tx, project_id, token, issues, rejected, incoming=False,
                                            include=include, current_only=current_only),
        key=lambda item: item.project.project_id,
    )
    dependents = nsmallest(
        _RESULT_LIMIT + 1, _dependency_items(tx, project_id, token, issues, rejected, incoming=True,
                                            include=include, current_only=current_only),
        key=lambda item: item.project.project_id,
    )
    return ProjectDependenciesResult(
        lookup, project, tuple(prerequisites[:_RESULT_LIMIT]), tuple(dependents[:_RESULT_LIMIT]),
        _summarize(issues), len(prerequisites) > _RESULT_LIMIT, len(dependents) > _RESULT_LIMIT,
        rejected_collections=frozenset(rejected),
    )


def get_project_dependencies(session: Session, project_id: str) -> ProjectDependenciesResult:
    """Read the immediate prerequisites and dependents of an exact project ID."""
    _validate_id(project_id, "project_id")
    return _read(session, "Project dependencies retrieval", lambda tx: _project_dependencies(tx, project_id))


def _project_details(node: _Fields, issues: Counter[IssueCode], rejected: set[str]) -> ProjectDetails:
    description = node["description"]
    if not _text(description):
        issues[IssueCode.MALFORMED_PROPERTIES] += 1
        description = None
    priority = node["priority"]
    if priority not in tuple(ProjectPriority):
        issues[IssueCode.MALFORMED_PROPERTIES] += 1
        priority = None
    try:
        start = date.fromisoformat(node["start_date"])
        end = date.fromisoformat(node["end_date"])
        if end < start:
            raise ValueError("Reversed project dates")
    except (TypeError, ValueError):
        issues[IssueCode.MALFORMED_PROPERTIES] += 1
        start = end = None
    if description is None or priority is None or start is None:
        rejected.add("details")
    return ProjectDetails(description, ProjectPriority(priority) if priority is not None else None, start, end)


def _project_context_endpoints(
    tx: ManagedTransaction, query: str, token: str, issues: Counter[IssueCode],
    label: EntityType, fields: tuple[str, ...], *,
    rejected: set[str], collection: str, missing: IssueCode | None = None,
) -> Iterator[_GroupedEdge]:
    seen = False
    for edge in _grouped_edges(tx, query, token):
        seen = True
        if _checked_endpoint(edge, label, issues, *fields):
            yield edge
        else:
            rejected.add(collection)
    if not seen and missing is not None:
        issues[missing] += 1


def _context_requirements(
    tx: ManagedTransaction, project_id: str, token: str, issues: Counter[IssueCode], rejected: set[str],
) -> Iterator[SkillRequirement]:
    for edge in _project_context_endpoints(
        tx, _PROJECT_REQUIREMENTS, token, issues, "Skill", ("name",),
        rejected=rejected, collection="requirements", missing=IssueCode.MISSING_REQUIREMENTS,
    ):
        proficiency = _proficiency(edge.properties["proficiency"])
        if proficiency is None:
            issues[IssueCode.MALFORMED_PROPERTIES] += 1
            rejected.add("requirements")
            continue
        node = edge.endpoint
        yield SkillRequirement(
            node["id"], node["name"], proficiency, _edge("Project", project_id, "REQUIRES_SKILL", "Skill", node["id"]),
        )


def _project_context(
    tx: ManagedTransaction, project_id: str, *, include: _Include = _all_items,
    client_field: Callable[[str, str, str], bool] | None = None,
) -> ProjectContextResult:
    lookup, node = _anchor(tx, _PROJECT_CONTEXT_ANCHOR, project_id, "Project")
    if node is None:
        return ProjectContextResult(lookup)
    project = _project_summary(node, project_id)
    if project is None:
        return ProjectContextResult(LookupStatus.MALFORMED_ANCHOR)

    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()
    token = node["token"]
    details = _project_details(node, issues, rejected)
    owner = _project_owner(tx, project_id, token, issues, rejected)

    def client_value(endpoint: _Fields, field: str) -> str | None:
        if client_field is not None and not client_field("Client", endpoint["id"], field):
            return None
        value = endpoint.get(field)
        return value if _text(value) else None

    required = _CLIENT_FIELDS if client_field is None else ("name",)
    client_edges = _project_context_endpoints(
        tx, _PROJECT_CLIENTS, token, issues, "Client", required, rejected=rejected, collection="clients",
    )
    clients = nsmallest(_RESULT_LIMIT + 1, (
        ProjectClient(
            endpoint["id"], endpoint["name"], client_value(endpoint, "industry"), client_value(endpoint, "country"),
            _edge("Project", project_id, "DELIVERED_FOR", "Client", endpoint["id"]),
        )
        for endpoint in (edge.endpoint for edge in client_edges) if include("clients", endpoint["id"])
    ), key=lambda item: item.client_id)
    technology_edges = _project_context_endpoints(
        tx, _PROJECT_TECHNOLOGIES, token, issues, "Technology", _TECHNOLOGY_FIELDS,
        rejected=rejected, collection="technologies", missing=IssueCode.MISSING_TECHNOLOGIES_USED,
    )
    technologies = nsmallest(_RESULT_LIMIT + 1, (
        ProjectTechnology(
            endpoint["id"], endpoint["name"], endpoint["category"],
            _edge("Project", project_id, "USES_TECHNOLOGY", "Technology", endpoint["id"]),
        )
        for endpoint in (edge.endpoint for edge in technology_edges) if include("technologies", endpoint["id"])
    ), key=lambda item: item.technology_id)
    requirements = nsmallest(
        _RESULT_LIMIT + 1, (item for item in _context_requirements(tx, project_id, token, issues, rejected)
                            if include("requirements", item.skill_id)),
        key=lambda item: item.skill_id,
    )
    return ProjectContextResult(
        lookup, project, details, owner, tuple(clients[:_RESULT_LIMIT]), tuple(technologies[:_RESULT_LIMIT]),
        tuple(requirements[:_RESULT_LIMIT]), _summarize(issues), len(clients) > _RESULT_LIMIT,
        len(technologies) > _RESULT_LIMIT, len(requirements) > _RESULT_LIMIT,
        rejected_collections=frozenset(rejected),
    )


def get_project_context(session: Session, project_id: str) -> ProjectContextResult:
    """Read recorded project details, ownership, clients, technologies, and requirements."""
    _validate_id(project_id, "project_id")
    return _read(session, "Project context retrieval", lambda tx: _project_context(tx, project_id))


def _employee_items(
    tx: ManagedTransaction, employee_id: str, query: str, label: EntityType,
    parse: Callable[[_GroupedEdge, str], _T | None], *fields: str, collection: str, include: _Include,
    on_date: date | None = None,
) -> tuple[LookupStatus, EmployeeSummary | None, tuple[_T, ...], tuple[DataIssue, ...], bool, frozenset[str]]:
    lookup, employee, token = _employee_anchor(tx, employee_id)
    if token is None:
        return lookup, employee, (), (), False, frozenset()

    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()

    def eligible_items():
        for edge in _grouped_edges(tx, query, token):
            if not _checked_endpoint(edge, label, issues, *fields):
                rejected.add(collection)
                continue
            item = parse(edge, employee_id)
            if item is None:
                issues[IssueCode.MALFORMED_PROPERTIES] += 1
                rejected.add(collection)
            elif on_date is not None and isinstance(item, EmployeeProjectAssignment) and (
                item.project.status not in (ProjectStatus.ACTIVE, ProjectStatus.PLANNED)
                or not item.start_date <= on_date <= item.end_date
            ):
                continue
            elif include(collection, edge.endpoint["id"]):
                yield edge.endpoint["id"], item

    items = nsmallest(_RESULT_LIMIT + 1, eligible_items(), key=lambda pair: pair[0])
    return (
        lookup, employee, tuple(item for _, item in items[:_RESULT_LIMIT]),
        _summarize(issues), len(items) > _RESULT_LIMIT, frozenset(rejected),
    )


def _employee_project_assignment(edge: _GroupedEdge, employee_id: str) -> EmployeeProjectAssignment | None:
    project_id = edge.endpoint["id"]
    project = _project_summary(edge.endpoint, project_id)
    properties = _assignment_properties(edge.properties)
    if project is None or properties is None:
        return None
    return EmployeeProjectAssignment(
        project, *properties, _edge("Employee", employee_id, "WORKS_ON", "Project", project_id),
    )


def _employee_projects(
    tx: ManagedTransaction, employee_id: str, *, include: _Include = _all_items, on_date: date | None = None,
) -> EmployeeProjectsResult:
    return EmployeeProjectsResult(*_employee_items(
        tx, employee_id, _EMPLOYEE_PROJECTS, "Project", _employee_project_assignment, "name",
        collection="assignments", include=include, on_date=on_date,
    ))


def get_employee_projects(session: Session, employee_id: str) -> EmployeeProjectsResult:
    """Read an employee's recorded project assignments by exact ID."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Employee projects retrieval", lambda tx: _employee_projects(tx, employee_id))


def _management_chain(
    tx: ManagedTransaction, employee_id: str, *, include: _Include = _all_items,
    continue_from: Callable[[str], bool] | None = None,
) -> ManagementChainResult:
    lookup, start, token = _employee_anchor(tx, employee_id)
    if start is None or token is None:
        return ManagementChainResult(lookup)
    current = start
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
        manager = _employee(manager_node)
        if not include("hops", manager.employee_id):
            termination = None
            break
        if len(hops) == _MANAGEMENT_DEPTH:
            termination = ChainTermination.DEPTH_LIMIT
            break
        hops.append(ManagementHop(
            manager, _edge("Employee", current.employee_id, "REPORTS_TO", "Employee", manager.employee_id),
        ))
        if continue_from is not None and not continue_from(manager.employee_id):
            termination = None
            break
        visited.add(token)
        current = manager

    rejected = termination in (
        ChainTermination.CEO_HAS_MANAGER, ChainTermination.AMBIGUOUS_MANAGER,
        ChainTermination.MALFORMED_MANAGER, ChainTermination.AMBIGUOUS_IDENTITY, ChainTermination.CYCLE,
    )
    return ManagementChainResult(
        lookup, start, tuple(hops), termination,
        rejected_collections=frozenset({"hops"}) if rejected else frozenset(),
    )


def get_management_chain(session: Session, employee_id: str) -> ManagementChainResult:
    """Follow the unambiguous prefix of an employee's reporting chain."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Management chain retrieval", lambda tx: _management_chain(tx, employee_id))


def _direct_reports(tx: ManagedTransaction, employee_id: str, *, include: _Include = _all_items) -> DirectReportsResult:
    lookup, manager, token = _employee_anchor(tx, employee_id)
    if token is None:
        return DirectReportsResult(lookup)

    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()

    def eligible_reports():
        for edge in _grouped_edges(tx, _DIRECT_REPORTS, token):
            node = edge.endpoint
            usable = _checked_endpoint(edge, "Employee", issues, *_EMPLOYEE_FIELDS)
            invalid_reporting = node["token"] == token or ("Employee" in node["labels"] and node["job_title"] == "CEO")
            if invalid_reporting:
                issues[IssueCode.INVALID_REPORTING_EDGE] += 1
            if usable and not invalid_reporting:
                if not include("reports", node["id"]):
                    continue
                yield DirectReport(
                    _employee(node), _edge("Employee", node["id"], "REPORTS_TO", "Employee", employee_id),
                )
            else:
                rejected.add("reports")

    reports = nsmallest(_RESULT_LIMIT + 1, eligible_reports(), key=lambda item: item.employee.employee_id)
    return DirectReportsResult(
        lookup, manager, tuple(reports[:_RESULT_LIMIT]), _summarize(issues), len(reports) > _RESULT_LIMIT,
        rejected_collections=frozenset(rejected),
    )


def get_direct_reports(session: Session, employee_id: str) -> DirectReportsResult:
    """Read an employee's unambiguous immediate reports by exact ID."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Direct reports retrieval", lambda tx: _direct_reports(tx, employee_id))


def _office(node: _Fields) -> OfficeSummary:
    return OfficeSummary(node["id"], node["name"], node["city"], node["country"])


def _employee_organization(tx: ManagedTransaction, employee_id: str) -> EmployeeOrganizationResult:
    lookup, employee, token = _employee_anchor(tx, employee_id)
    if token is None:
        return EmployeeOrganizationResult(lookup)

    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()
    department_node = _single_endpoint(
        _grouped_edges(tx, _EMPLOYEE_DEPARTMENT, token), "Department", IssueCode.MISSING_DEPARTMENT, issues, "name",
        rejected=rejected, collection="department",
    )
    office_node = _single_endpoint(
        _grouped_edges(tx, _EMPLOYEE_BASE_OFFICE, token), "Office", IssueCode.MISSING_BASE_OFFICE, issues, *_OFFICE_FIELDS,
        rejected=rejected, collection="office",
    )
    department = None
    if department_node is not None:
        department_id = department_node["id"]
        department = EmployeeDepartment(
            DepartmentSummary(department_id, department_node["name"]),
            _edge("Employee", employee_id, "WORKS_IN", "Department", department_id),
        )
    office = None
    if office_node is not None:
        office = EmployeeBaseOffice(
            _office(office_node), _edge("Employee", employee_id, "BASED_AT", "Office", office_node["id"]),
        )
    return EmployeeOrganizationResult(
        lookup, employee, department, office, _summarize(issues), rejected_collections=frozenset(rejected),
    )


def get_employee_organization(session: Session, employee_id: str) -> EmployeeOrganizationResult:
    """Read an employee's recorded department and base office by exact ID."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Employee organization retrieval", lambda tx: _employee_organization(tx, employee_id))


def _department_endpoints(
    tx: ManagedTransaction, query: str, token: str, label: EntityType, issues: Counter[IssueCode], *fields: str,
    rejected: set[str], collection: str, include: _Include,
    current_only: bool = False, leader: _Fields | None = None,
) -> tuple[list[_Fields], bool]:
    seen_edge = leader_found = False

    def eligible_endpoints():
        nonlocal seen_edge, leader_found
        for edge in _grouped_edges(tx, query, token):
            seen_edge = True
            if not _checked_endpoint(edge, label, issues, *fields):
                rejected.add(collection)
                continue
            if current_only and edge.endpoint["status"] not in (ProjectStatus.ACTIVE, ProjectStatus.PLANNED):
                continue
            if include(collection, edge.endpoint["id"]):
                # Membership is about the entire eligible set, including rows beyond the cutoff.
                if leader is not None and edge.endpoint["token"] == leader["token"]:
                    leader_found = True
                yield edge.endpoint

    endpoints = nsmallest(_RESULT_LIMIT + 1, eligible_endpoints(), key=lambda node: node["id"])
    if leader is not None and not leader_found:
        issues[IssueCode.LEADER_MEMBERSHIP_MISMATCH] += 1
    return endpoints, seen_edge


def _department_organization(
    tx: ManagedTransaction, department_id: str, *, include: _Include = _all_items, current_only: bool = False,
) -> DepartmentOrganizationResult:
    lookup, node = _anchor(tx, _DEPARTMENT_ANCHOR, department_id, "Department")
    if node is None:
        return DepartmentOrganizationResult(lookup)
    if not _text(node["name"]):
        return DepartmentOrganizationResult(LookupStatus.MALFORMED_ANCHOR)

    department = DepartmentSummary(department_id, node["name"])
    token = node["token"]
    issues: Counter[IssueCode] = Counter()
    rejected: set[str] = set()
    leader_node = _single_endpoint(
        _grouped_edges(tx, _DEPARTMENT_LEADER, token),
        "Employee", IssueCode.MISSING_DEPARTMENT_LEADER, issues, *_EMPLOYEE_FIELDS,
        rejected=rejected, collection="leader",
    )
    members, _ = _department_endpoints(
        tx, _DEPARTMENT_MEMBERS, token, "Employee", issues, *_EMPLOYEE_FIELDS,
        rejected=rejected, collection="members", include=include, leader=leader_node,
    )
    offices, seen_office = _department_endpoints(
        tx, _DEPARTMENT_OFFICES, token, "Office", issues, *_OFFICE_FIELDS, rejected=rejected, collection="offices", include=include,
    )
    projects, _ = _department_endpoints(
        tx, _DEPARTMENT_PROJECTS, token, "Project", issues, "name", "status", rejected=rejected,
        collection="projects", include=include, current_only=current_only,
    )
    if not seen_office:
        issues[IssueCode.MISSING_DEPARTMENT_OFFICE] += 1

    leader = None
    if leader_node is not None:
        leader = DepartmentLeader(
            _employee(leader_node), _edge("Employee", leader_node["id"], "LEADS", "Department", department_id),
        )

    return DepartmentOrganizationResult(
        lookup, department, leader,
        members=tuple(
            DepartmentMember(_employee(member), _edge("Employee", member["id"], "WORKS_IN", "Department", department_id))
            for member in members[:_RESULT_LIMIT]
        ),
        offices=tuple(
            DepartmentOffice(_office(office), _edge("Department", department_id, "LOCATED_AT", "Office", office["id"]))
            for office in offices[:_RESULT_LIMIT]
        ),
        projects=tuple(
            DepartmentProject(
                ProjectSummary(project["id"], project["name"], ProjectStatus(project["status"])),
                _edge("Department", department_id, "OWNS", "Project", project["id"]),
            )
            for project in projects[:_RESULT_LIMIT]
        ),
        issues=_summarize(issues),
        members_truncated=len(members) > _RESULT_LIMIT,
        offices_truncated=len(offices) > _RESULT_LIMIT,
        projects_truncated=len(projects) > _RESULT_LIMIT,
        rejected_collections=frozenset(rejected),
    )


def get_department_organization(session: Session, department_id: str) -> DepartmentOrganizationResult:
    """Read a department's recorded leader, members, offices, and projects by exact ID."""
    _validate_id(department_id, "department_id")
    return _read(session, "Department organization retrieval", lambda tx: _department_organization(tx, department_id))


def _proficiency(value: object) -> Proficiency | None:
    if isinstance(value, str) and value in _PROFICIENCY_RANK:
        return Proficiency(value)
    return None


def _years_experience(value: object) -> float | None:
    if type(value) in (int, float) and isfinite(value) and value >= 0:
        return float(value)
    return None


def _employee_skill(edge: _GroupedEdge, employee_id: str) -> EmployeeSkill | None:
    proficiency = _proficiency(edge.properties["proficiency"])
    years = _years_experience(edge.properties["years_experience"])
    if proficiency is None or years is None:
        return None
    skill = edge.endpoint
    return EmployeeSkill(
        skill["id"], skill["name"], skill["category"], proficiency, years,
        _edge("Employee", employee_id, "HAS_SKILL", "Skill", skill["id"]),
    )


def _employee_skills(tx: ManagedTransaction, employee_id: str, *, include: _Include = _all_items) -> EmployeeSkillsResult:
    return EmployeeSkillsResult(*_employee_items(
        tx, employee_id, _EMPLOYEE_SKILLS, "Skill", _employee_skill, *_CATALOG_FIELDS, collection="skills", include=include,
    ))


def get_employee_skills(session: Session, employee_id: str) -> EmployeeSkillsResult:
    """Read an employee's recorded skills and proficiency by exact ID."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Employee skills retrieval", lambda tx: _employee_skills(tx, employee_id))


def _employee_technology(edge: _GroupedEdge, employee_id: str) -> EmployeeTechnology | None:
    years = _years_experience(edge.properties["years_experience"])
    if years is None:
        return None
    technology = edge.endpoint
    return EmployeeTechnology(
        technology["id"], technology["name"], technology["category"], years,
        _edge("Employee", employee_id, "HAS_EXPERIENCE_WITH", "Technology", technology["id"]),
    )


def _employee_technologies(tx: ManagedTransaction, employee_id: str, *, include: _Include = _all_items) -> EmployeeTechnologiesResult:
    return EmployeeTechnologiesResult(*_employee_items(
        tx, employee_id, _EMPLOYEE_TECHNOLOGIES, "Technology", _employee_technology, *_CATALOG_FIELDS,
        collection="technologies", include=include,
    ))


def get_employee_technologies(session: Session, employee_id: str) -> EmployeeTechnologiesResult:
    """Read an employee's recorded technology experience by exact ID."""
    _validate_id(employee_id, "employee_id")
    return _read(session, "Employee technologies retrieval", lambda tx: _employee_technologies(tx, employee_id))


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
    tx: ManagedTransaction, requirements: dict[str, SkillRequirement], issues: Counter[IssueCode], rejected: set[str],
) -> Iterator[SkillCoverageCandidate]:
    for row in tx.run(_SKILL_CANDIDATES, skill_tokens=list(requirements)):
        employee = row["employee"]
        issue = _endpoint_issue(employee, "Employee", *_EMPLOYEE_FIELDS)
        unusable = issue is not None
        if issue is not None:
            issues[issue] += 1
        status = employee["employment_status"]
        known_status = status in tuple(EmploymentStatus)
        disqualified = "Employee" not in employee["labels"] or (known_status and status != EmploymentStatus.ACTIVE)
        if not known_status:
            issues[IssueCode.MALFORMED_PROPERTIES] += 1
            unusable = True

        levels = {}
        seen_tokens = set()
        for skill in row["skills"]:
            token = skill["token"]
            seen_tokens.add(token)
            if skill["edge_count"] != 1:
                issues[IssueCode.DUPLICATE_EDGE] += 1
                unusable = True
                continue
            level = _proficiency(skill["proficiency"])
            if level is None:
                issues[IssueCode.MALFORMED_PROPERTIES] += 1
                unusable = True
                continue
            requirement = requirements[token]
            if _PROFICIENCY_RANK[level] >= _PROFICIENCY_RANK[requirement.required_proficiency]:
                levels[token] = level
            else:
                disqualified = True

        # A malformed or duplicate edge still establishes that the required skill has an edge.
        if unusable and not disqualified and requirements.keys() <= seen_tokens:
            rejected.add("candidates")

        if issue is None and status == EmploymentStatus.ACTIVE and len(levels) == len(requirements):
            yield SkillCoverageCandidate(_employee(employee), tuple(
                SkillCoverageEvidence(
                    requirement, levels[token],
                    _edge("Employee", employee["id"], "HAS_SKILL", "Skill", requirement.skill_id),
                )
                for token, requirement in requirements.items()
            ))


def _recorded_skill_coverage(tx: ManagedTransaction, project_id: str, *, include: _Include = _all_items) -> RecordedSkillCoverageResult:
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
        return RecordedSkillCoverageResult(
            lookup, project, CoverageAssessment.INDETERMINATE, issues=_summarize(issues),
            rejected_collections=frozenset({"requirements"}),
        )

    rejected: set[str] = set()
    if not all(include("requirements", item.skill_id) for item in requirements.values()):
        return RecordedSkillCoverageResult(lookup, project, CoverageAssessment.INDETERMINATE)
    candidates = nsmallest(
        _RESULT_LIMIT + 1, (item for item in _skill_candidates(tx, requirements, issues, rejected)
                            if include("candidates", item.employee.employee_id)),
        key=lambda candidate: candidate.employee.employee_id,
    )
    return RecordedSkillCoverageResult(
        lookup, project, CoverageAssessment.ASSESSED, tuple(requirements.values()),
        tuple(candidates[:_RESULT_LIMIT]), _summarize(issues), len(candidates) > _RESULT_LIMIT,
        rejected_collections=frozenset(rejected),
    )


def get_recorded_skill_coverage(session: Session, project_id: str) -> RecordedSkillCoverageResult:
    """Assess recorded skills of active employees against all project requirements."""
    _validate_id(project_id, "project_id")
    return _read(session, "Recorded skill coverage retrieval", lambda tx: _recorded_skill_coverage(tx, project_id))
