"""Scoped outputs deliberately have no global completeness or diagnostic fields."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Generic, TypeVar
from uuid import UUID

from graphrag import retrieval_models as rm
from graphrag.synthetic_data.schema import ProjectPriority

from .contracts import ApprovedSummary, AuthorizationRequest, InformationClass


@dataclass(frozen=True, slots=True)
class RosterEntry:
    employee: rm.EmployeeSummary
    role: str


@dataclass(frozen=True, slots=True)
class Staffing:
    project: rm.ProjectSummary
    owner: rm.ProjectOwnership | None
    manager: rm.ProjectManagement | None
    assignments: tuple[RosterEntry | rm.ProjectAssignment, ...]
    truncated: bool


@dataclass(frozen=True, slots=True)
class Client:
    client_id: str
    name: str
    industry: str | None
    country: str | None


@dataclass(frozen=True, slots=True)
class ProjectContext:
    project: rm.ProjectSummary
    owner: rm.ProjectOwnership | None
    description: str | None
    start_date: date | None
    end_date: date | None
    priority: ProjectPriority | None
    clients: tuple[Client, ...]
    technologies: tuple[rm.ProjectTechnology, ...]
    requirements: tuple[rm.SkillRequirement, ...]
    clients_truncated: bool
    technologies_truncated: bool
    requirements_truncated: bool


@dataclass(frozen=True, slots=True)
class RecordedMatches:
    project: rm.ProjectSummary
    candidates: tuple[rm.EmployeeSummary, ...]
    truncated: bool


@dataclass(frozen=True, slots=True)
class ReportingPath:
    employee: rm.EmployeeSummary
    hops: tuple[rm.ManagementHop, ...]
    truncated: bool = False


T = TypeVar("T")


@dataclass(frozen=True, slots=True, repr=False)
class Provenance:
    request: AuthorizationRequest
    classification: InformationClass
    publication_id: UUID
    valid_until: datetime

    def valid(self) -> bool:
        return (type(self.request) is AuthorizationRequest and type(self.classification) is InformationClass
                and type(self.publication_id) is UUID and bool(self.publication_id.int)
                and type(self.valid_until) is datetime and self.valid_until.tzinfo is UTC)

    def __post_init__(self):
        if not self.valid():
            raise ValueError("Invalid evidence provenance.")


@dataclass(frozen=True, slots=True)
class ScopedResult(Generic[T]):
    """Visible facts only. Absence never establishes global absence."""
    value: T
    summaries: tuple[ApprovedSummary, ...] = ()
    provenance: Provenance | None = field(default=None, repr=False)
