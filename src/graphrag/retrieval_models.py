"""Immutable results and graph evidence returned by retrieval operations."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from graphrag.synthetic_data.schema import EntityType, Proficiency, ProjectPriority, ProjectStatus, RelationshipType


class LookupStatus(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    AMBIGUOUS_ANCHOR = "ambiguous_anchor"
    MALFORMED_ANCHOR = "malformed_anchor"


class IssueCode(StrEnum):
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    CONFLICTING_EDGES = "conflicting_edges"
    DUPLICATE_EDGE = "duplicate_edge"
    INVALID_REPORTING_EDGE = "invalid_reporting_edge"
    INVALID_DEPENDENCY_EDGE = "invalid_dependency_edge"
    LEADER_MEMBERSHIP_MISMATCH = "leader_membership_mismatch"
    MALFORMED_ENDPOINT = "malformed_endpoint"
    MALFORMED_PROPERTIES = "malformed_properties"
    MISSING_ASSIGNMENT = "missing_assignment"
    MISSING_BASE_OFFICE = "missing_base_office"
    MISSING_DEPARTMENT = "missing_department"
    MISSING_DEPARTMENT_LEADER = "missing_department_leader"
    MISSING_DEPARTMENT_OFFICE = "missing_department_office"
    MISSING_MANAGER = "missing_manager"
    MISSING_MANAGER_ASSIGNMENT = "missing_manager_assignment"
    MISSING_OWNER = "missing_owner"
    MISSING_REQUIREMENTS = "missing_requirements"
    MISSING_TECHNOLOGIES_USED = "missing_technologies_used"


@dataclass(frozen=True)
class DataIssue:
    code: IssueCode
    count: int


@dataclass(frozen=True)
class EntityIdentity:
    label: EntityType
    business_id: str


@dataclass(frozen=True)
class EdgeEvidence:
    source: EntityIdentity
    relationship_type: RelationshipType
    target: EntityIdentity


@dataclass(frozen=True)
class EmployeeSummary:
    employee_id: str
    first_name: str
    last_name: str
    job_title: str


@dataclass(frozen=True)
class DepartmentSummary:
    department_id: str
    name: str


@dataclass(frozen=True)
class OfficeSummary:
    office_id: str
    name: str
    city: str
    country: str


@dataclass(frozen=True)
class ProjectSummary:
    project_id: str
    name: str
    status: ProjectStatus


class EntityResolutionStatus(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    AMBIGUOUS = "ambiguous"
    INDETERMINATE = "indeterminate"
    SEARCH_LIMIT = "search_limit"


class EntitySuggestionsStatus(StrEnum):
    SUGGESTIONS = "suggestions"
    NOT_FOUND = "not_found"
    INDETERMINATE = "indeterminate"
    SEARCH_LIMIT = "search_limit"


class EntityMatchBasis(StrEnum):
    EXACT_ID = "exact_id"
    NORMALIZED_FULL_NAME = "normalized_full_name"
    TOKEN_PREFIX = "token_prefix"


@dataclass(frozen=True)
class EntityCandidate:
    identity: EntityIdentity
    summary: EmployeeSummary | ProjectSummary
    match_basis: EntityMatchBasis

    @property
    def display_name(self) -> str:
        if isinstance(self.summary, EmployeeSummary):
            return f"{self.summary.first_name} {self.summary.last_name}"
        return self.summary.name


@dataclass(frozen=True)
class EntityResolutionResult:
    status: EntityResolutionStatus
    candidates: tuple[EntityCandidate, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class EntitySuggestionsResult:
    status: EntitySuggestionsStatus
    candidates: tuple[EntityCandidate, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class ProjectOwnership:
    department: DepartmentSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ProjectManagement:
    employee: EmployeeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ProjectAssignment:
    employee: EmployeeSummary
    role: str
    allocation_percentage: float
    start_date: date
    end_date: date
    evidence: EdgeEvidence


class _RejectedCollectionSnapshot:
    """Own the collection metadata even when a caller supplies a mutable set."""

    rejected_collections: frozenset[str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "rejected_collections", frozenset(self.rejected_collections))


@dataclass(frozen=True)
class ProjectStaffingResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    project: ProjectSummary | None = None
    owner: ProjectOwnership | None = None
    manager: ProjectManagement | None = None
    assignments: tuple[ProjectAssignment, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EmployeeProjectAssignment:
    project: ProjectSummary
    role: str
    allocation_percentage: float
    start_date: date
    end_date: date
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeProjectsResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    assignments: tuple[EmployeeProjectAssignment, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EmployeeSkill:
    skill_id: str
    name: str
    category: str
    proficiency: Proficiency
    years_experience: float
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeSkillsResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    skills: tuple[EmployeeSkill, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EmployeeTechnology:
    technology_id: str
    name: str
    category: str
    years_experience: float
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeTechnologiesResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    technologies: tuple[EmployeeTechnology, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


class ChainTermination(StrEnum):
    REACHED_CEO = "reached_ceo"
    CEO_HAS_MANAGER = "ceo_has_manager"
    MISSING_MANAGER = "missing_manager"
    AMBIGUOUS_MANAGER = "ambiguous_manager"
    MALFORMED_MANAGER = "malformed_manager"
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    CYCLE = "cycle"
    DEPTH_LIMIT = "depth_limit"


@dataclass(frozen=True)
class ManagementHop:
    manager: EmployeeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ManagementChainResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    hops: tuple[ManagementHop, ...] = ()
    termination: ChainTermination | None = None
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DirectReport:
    employee: EmployeeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class DirectReportsResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    manager: EmployeeSummary | None = None
    reports: tuple[DirectReport, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EmployeeDepartment:
    department: DepartmentSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeBaseOffice:
    office: OfficeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeOrganizationResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    department: EmployeeDepartment | None = None
    office: EmployeeBaseOffice | None = None
    issues: tuple[DataIssue, ...] = ()
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DepartmentLeader:
    employee: EmployeeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class DepartmentMember:
    employee: EmployeeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class DepartmentOffice:
    office: OfficeSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class DepartmentProject:
    project: ProjectSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class DepartmentOrganizationResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    department: DepartmentSummary | None = None
    leader: DepartmentLeader | None = None
    members: tuple[DepartmentMember, ...] = ()
    offices: tuple[DepartmentOffice, ...] = ()
    projects: tuple[DepartmentProject, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    members_truncated: bool = False
    offices_truncated: bool = False
    projects_truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


class CoverageAssessment(StrEnum):
    ASSESSED = "assessed"
    INDETERMINATE = "indeterminate"
    REQUIREMENT_LIMIT = "requirement_limit"


@dataclass(frozen=True)
class SkillRequirement:
    skill_id: str
    skill_name: str
    required_proficiency: Proficiency
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ProjectDependency:
    project: ProjectSummary
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ProjectDependenciesResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    project: ProjectSummary | None = None
    prerequisites: tuple[ProjectDependency, ...] = ()
    dependents: tuple[ProjectDependency, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    prerequisites_truncated: bool = False
    dependents_truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ProjectDetails:
    description: str | None
    priority: ProjectPriority | None
    start_date: date | None
    end_date: date | None


@dataclass(frozen=True)
class ProjectClient:
    client_id: str
    name: str
    industry: str | None
    country: str | None
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ProjectTechnology:
    technology_id: str
    name: str
    category: str
    evidence: EdgeEvidence


@dataclass(frozen=True)
class ProjectContextResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    project: ProjectSummary | None = None
    details: ProjectDetails | None = None
    owner: ProjectOwnership | None = None
    clients: tuple[ProjectClient, ...] = ()
    technologies: tuple[ProjectTechnology, ...] = ()
    requirements: tuple[SkillRequirement, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    clients_truncated: bool = False
    technologies_truncated: bool = False
    requirements_truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SkillCoverageEvidence:
    requirement: SkillRequirement
    recorded_proficiency: Proficiency
    evidence: EdgeEvidence


@dataclass(frozen=True)
class SkillCoverageCandidate:
    employee: EmployeeSummary
    skills: tuple[SkillCoverageEvidence, ...]


@dataclass(frozen=True)
class RecordedSkillCoverageResult(_RejectedCollectionSnapshot):
    lookup: LookupStatus
    project: ProjectSummary | None = None
    assessment: CoverageAssessment | None = None
    requirements: tuple[SkillRequirement, ...] = ()
    candidates: tuple[SkillCoverageCandidate, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
    rejected_collections: frozenset[str] = frozenset()
