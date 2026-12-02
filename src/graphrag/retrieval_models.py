"""Immutable results and graph evidence returned by retrieval operations."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from graphrag.synthetic_data.schema import EntityType, ProjectStatus, RelationshipType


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
