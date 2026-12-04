"""Immutable results and graph evidence returned by retrieval operations."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from graphrag.synthetic_data.schema import EntityType, Proficiency, ProjectStatus, RelationshipType


class LookupStatus(StrEnum):
    FOUND = "found"
    NOT_FOUND = "not_found"
    AMBIGUOUS_ANCHOR = "ambiguous_anchor"
    MALFORMED_ANCHOR = "malformed_anchor"


class IssueCode(StrEnum):
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    CONFLICTING_EDGES = "conflicting_edges"
    DUPLICATE_EDGE = "duplicate_edge"
    MALFORMED_ENDPOINT = "malformed_endpoint"
    MALFORMED_PROPERTIES = "malformed_properties"
    MISSING_ASSIGNMENT = "missing_assignment"
    MISSING_MANAGER = "missing_manager"
    MISSING_MANAGER_ASSIGNMENT = "missing_manager_assignment"
    MISSING_OWNER = "missing_owner"
    MISSING_REQUIREMENTS = "missing_requirements"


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


@dataclass(frozen=True)
class ProjectStaffingResult:
    lookup: LookupStatus
    project: ProjectSummary | None = None
    owner: ProjectOwnership | None = None
    manager: ProjectManagement | None = None
    assignments: tuple[ProjectAssignment, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class EmployeeProjectAssignment:
    project: ProjectSummary
    role: str
    allocation_percentage: float
    start_date: date
    end_date: date
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeProjectsResult:
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    assignments: tuple[EmployeeProjectAssignment, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class EmployeeSkill:
    skill_id: str
    name: str
    category: str
    proficiency: Proficiency
    years_experience: float
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeSkillsResult:
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    skills: tuple[EmployeeSkill, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class EmployeeTechnology:
    technology_id: str
    name: str
    category: str
    years_experience: float
    evidence: EdgeEvidence


@dataclass(frozen=True)
class EmployeeTechnologiesResult:
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    technologies: tuple[EmployeeTechnology, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False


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
class ManagementChainResult:
    lookup: LookupStatus
    employee: EmployeeSummary | None = None
    hops: tuple[ManagementHop, ...] = ()
    termination: ChainTermination | None = None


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
class SkillCoverageEvidence:
    requirement: SkillRequirement
    recorded_proficiency: Proficiency
    evidence: EdgeEvidence


@dataclass(frozen=True)
class SkillCoverageCandidate:
    employee: EmployeeSummary
    skills: tuple[SkillCoverageEvidence, ...]


@dataclass(frozen=True)
class RecordedSkillCoverageResult:
    lookup: LookupStatus
    project: ProjectSummary | None = None
    assessment: CoverageAssessment | None = None
    requirements: tuple[SkillRequirement, ...] = ()
    candidates: tuple[SkillCoverageCandidate, ...] = ()
    issues: tuple[DataIssue, ...] = ()
    truncated: bool = False
