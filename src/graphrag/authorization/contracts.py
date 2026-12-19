"""Immutable inputs supplied by trusted application integrations, never by model tools."""

from dataclasses import dataclass, fields
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Protocol

from graphrag.identity import PrincipalId, RequestContext
from graphrag.publication import _token
from graphrag.retrieval_models import EntityIdentity
from graphrag.synthetic_data.schema import EmploymentStatus, ProjectStatus


def utc_interval(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """Compare absolute instants even when both bounds share a repeated local hour."""
    try:
        if all(type(t) is datetime and t.utcoffset() is not None for t in (start, end)):
            start, end = start.astimezone(UTC), end.astimezone(UTC)
            if start < end:
                return start, end
    except (OverflowError, TypeError, ValueError):
        pass
    raise ValueError("Invalid validity interval.")


class Operation(StrEnum):
    RESOLVE = "resolve_entity"
    SUGGEST = "suggest_entities"
    PROJECTS = "get_employee_projects"
    SKILLS = "get_employee_skills"
    TECHNOLOGIES = "get_employee_technologies"
    CHAIN = "get_management_chain"
    REPORTS = "get_direct_reports"
    ORGANIZATION = "get_employee_organization"
    DEPARTMENT = "get_department_organization"
    STAFFING = "get_project_staffing"
    DEPENDENCIES = "get_project_dependencies"
    CONTEXT = "get_project_context"
    COVERAGE = "get_recorded_skill_coverage"


class AccessPurpose(StrEnum):
    COLLABORATION = "collaboration"
    DELIVERY = "delivery"
    PERSONNEL = "personnel"
    HR = "hr"


class InformationClass(StrEnum):
    INTERNAL = "C1"
    RESTRICTED = "C2"
    CONFIDENTIAL = "C3"
    HIGHLY_CONFIDENTIAL = "C4"


class DenialReason(StrEnum):
    IDENTITY = "identity"
    AUTHORITY = "authority"
    SCOPE = "scope"


class Product(StrEnum):
    WORKLOAD = "workload"
    STAFFING_TOTAL = "staffing_total"
    SKILL_DISTRIBUTION = "skill_distribution"
    HISTORY = "history"


@dataclass(frozen=True, slots=True)
class HistoricalSummary:
    project_id: str
    name: str
    status: ProjectStatus

    def __post_init__(self):
        if (type(self.project_id) is not str or not self.project_id or type(self.name) is not str
                or not self.name.strip() or type(self.status) is not ProjectStatus):
            raise ValueError("Invalid historical summary.")


@dataclass(frozen=True, slots=True)
class ApprovedSummary:
    """Precomputed by the information owner for this exact population and purpose."""
    product: Product
    anchor: str
    value: int | float | HistoricalSummary
    skill_id: str | None = None

    def __post_init__(self):
        if type(self.product) is not Product or type(self.anchor) is not str or not self.anchor:
            raise ValueError("Invalid summary.")
        if self.product is Product.SKILL_DISTRIBUTION:
            if type(self.skill_id) is not str or not self.skill_id:
                raise ValueError("Missing skill.")
        elif self.skill_id is not None:
            raise ValueError("Unexpected skill.")
        if self.product is Product.HISTORY:
            valid = type(self.value) is HistoricalSummary
        elif self.product is Product.WORKLOAD:
            valid = type(self.value) in (float, int) and 0 <= self.value < float("inf")
        else:
            valid = type(self.value) is int and self.value >= 0
        if not valid:
            raise ValueError("Invalid summary value.")


@dataclass(frozen=True, slots=True)
class AuthorizationRequest:
    operation: Operation
    purpose: AccessPurpose
    label: str
    identifier: str | None = None  # absent only for population discovery


@dataclass(frozen=True, slots=True)
class Assignment:
    project: str
    start: date
    end: date

    def __post_init__(self):
        if (type(self.project) is not str or not self.project or type(self.start) is not date
                or type(self.end) is not date or self.start > self.end):
            raise ValueError("Invalid assignment.")


@dataclass(frozen=True, slots=True, repr=False)
class AuthorizationFacts:
    """One principal's verified, purpose-bound, effective mandates for one business day.

    Sources must omit disputed or unverified grants and bound validity by the earliest
    source expiry and business-day rollover. Pair keys preserve resource ownership.
    """
    identity: PrincipalId
    purpose: AccessPurpose
    valid_from: datetime
    valid_until: datetime
    business_date: date
    status: EmploymentStatus
    namespace: str
    leave_approved: bool = False
    directory: frozenset[str] = frozenset()
    departments: frozenset[str] = frozenset()
    offices: frozenset[str] = frozenset()
    skills: frozenset[str] = frozenset()
    technologies: frozenset[str] = frozenset()
    current_projects: frozenset[str] = frozenset()
    memberships: frozenset[Assignment] = frozenset()
    managed: frozenset[str] = frozenset()
    led: frozenset[str] = frozenset()
    owned: frozenset[tuple[str, str]] = frozenset()  # department, project
    supervised: frozenset[tuple[str, str]] = frozenset()  # department, employee
    hr_population: frozenset[str] = frozenset()
    termination_cases: frozenset[str] = frozenset()
    dependencies: frozenset[tuple[str, str]] = frozenset()
    clients: frozenset[tuple[str, str, str]] = frozenset()  # project, client, field
    candidates: frozenset[tuple[str, str]] = frozenset()  # project, employee
    restricted: frozenset[EntityIdentity] = frozenset()
    products: frozenset[tuple[Product, str]] = frozenset()
    summaries: frozenset[ApprovedSummary] = frozenset()

    def __post_init__(self):
        if (type(self.identity) is not PrincipalId or type(self.purpose) is not AccessPurpose
                or type(self.business_date) is not date or type(self.status) is not EmploymentStatus
                or type(self.leave_approved) is not bool):
            raise ValueError("Invalid authority snapshot.")
        _token(self.namespace)
        start, end = utc_interval(self.valid_from, self.valid_until)
        object.__setattr__(self, "valid_from", start)
        object.__setattr__(self, "valid_until", end)
        for item in fields(self):
            if item.name in _SCALARS:
                continue
            values = getattr(self, item.name)
            if type(values) is not frozenset or not all(_valid_entry(item.name, x) for x in values):
                raise ValueError("Invalid authority collection.")
        keys = {(s.product, s.anchor, s.skill_id,
                 s.value.project_id if s.product is Product.HISTORY else None) for s in self.summaries}
        if len(keys) != len(self.summaries):
            raise ValueError("Conflicting summary values.")


_SCALARS = {"identity", "purpose", "valid_from", "valid_until", "business_date", "status", "namespace", "leave_approved"}


def _valid_entry(name, value):
    if name == "summaries":
        return type(value) is ApprovedSummary
    if name == "memberships":
        return type(value) is Assignment
    if name == "restricted":
        return type(value) is EntityIdentity and all(type(x) is str and x for x in (value.label, value.business_id))
    if name == "products":
        return (type(value) is tuple and len(value) == 2 and type(value[0]) is Product
                and type(value[1]) is str and bool(value[1]))
    if name in {"owned", "supervised", "candidates", "dependencies", "clients"}:
        return (type(value) is tuple and len(value) == (3 if name == "clients" else 2)
                and all(type(x) is str and x for x in value))
    return type(value) is str and bool(value)


class AuthoritySource(Protocol):
    def snapshot(self, context: RequestContext, request: AuthorizationRequest) -> AuthorizationFacts:
        """Return a current verified snapshot or raise if authority is unavailable."""
        ...


class AccessDenied(Exception):
    def __init__(self):
        super().__init__("Requested information is unavailable.")


class _ResourceLimit(AccessDenied):
    """Terminal enterprise admission failure. Never eligible for partial recovery."""
