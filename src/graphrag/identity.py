"""Identity contracts. Only a trusted integration can establish an authenticated principal."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4


class ExecutionMode(StrEnum):
    LOCAL = "local"
    ENTERPRISE = "enterprise"


class BusinessRole(StrEnum):
    EMPLOYEE = "employee"
    PROJECT_MANAGER = "project_manager"
    DEPARTMENT_MANAGER = "department_manager"
    HR_SPECIALIST = "hr_specialist"
    PLATFORM_ADMINISTRATOR = "platform_administrator"


class IdentityIssue(StrEnum):
    INVALID = "Invalid identity context."
    MISSING = "Authentication required."
    NOT_CURRENT = "Identity is not current."
    UNAVAILABLE = "Identity service unavailable."
    DISABLED = "Enterprise chat is unavailable."


class IdentityError(ValueError):
    def __init__(self, issue: IdentityIssue):
        self.issue = issue if type(issue) is IdentityIssue else IdentityIssue.INVALID
        super().__init__(self.issue.value)


def _identifier(value: str) -> None:
    if type(value) is not str or not value.strip():
        raise IdentityError(IdentityIssue.INVALID)
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise IdentityError(IdentityIssue.INVALID) from None


def _utc(value: datetime) -> datetime:
    if type(value) is datetime and value.tzinfo is not None:
        try:
            if value.utcoffset() is not None:
                return value.astimezone(UTC)
        except (OverflowError, ValueError, TypeError):
            pass
    raise IdentityError(IdentityIssue.INVALID)


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True, repr=False)
class PrincipalId:
    issuer: str
    subject: str

    def __post_init__(self) -> None:
        _identifier(self.issuer)
        _identifier(self.subject)


@dataclass(frozen=True, slots=True, repr=False)
class AuthenticatedPrincipal:
    identity: PrincipalId
    roles: frozenset[BusinessRole]
    valid_from: datetime
    valid_until: datetime
    employee_id: str | None = None

    def __post_init__(self) -> None:
        if type(self.identity) is not PrincipalId or type(self.roles) is not frozenset:
            raise IdentityError(IdentityIssue.INVALID)
        if any(type(role) is not BusinessRole for role in self.roles):
            raise IdentityError(IdentityIssue.INVALID)
        if self.employee_id is not None:
            _identifier(self.employee_id)
        start, end = _utc(self.valid_from), _utc(self.valid_until)
        if start >= end:
            raise IdentityError(IdentityIssue.INVALID)
        object.__setattr__(self, "valid_from", start)
        object.__setattr__(self, "valid_until", end)


class IdentityProvider(Protocol):
    def current_principal(self) -> AuthenticatedPrincipal:
        """Return verified identity and role assignments or raise IdentityError."""
        ...


@dataclass(frozen=True, slots=True, repr=False)
class RequestContext:
    mode: ExecutionMode
    created_at: datetime
    principal: AuthenticatedPrincipal | None = None
    request_id: UUID = field(default_factory=uuid4, init=False)

    def __post_init__(self) -> None:
        now = _utc(self.created_at)
        object.__setattr__(self, "created_at", now)
        if self.mode is ExecutionMode.LOCAL and self.principal is None:
            return
        if self.mode is not ExecutionMode.ENTERPRISE:
            raise IdentityError(IdentityIssue.INVALID)
        if self.principal is None:
            raise IdentityError(IdentityIssue.MISSING)
        if type(self.principal) is not AuthenticatedPrincipal:
            raise IdentityError(IdentityIssue.INVALID)
        if not self.principal.valid_from <= now < self.principal.valid_until:
            raise IdentityError(IdentityIssue.NOT_CURRENT)


def local_context(*, clock: Callable[[], datetime] = _now) -> RequestContext:
    return RequestContext(ExecutionMode.LOCAL, clock())


def enterprise_context(provider: IdentityProvider, *, clock: Callable[[], datetime] = _now) -> RequestContext:
    """Capture a verified snapshot for integration tests. Enterprise execution remains closed."""
    try:
        principal = provider.current_principal()
    except IdentityError:
        raise
    except Exception:
        raise IdentityError(IdentityIssue.UNAVAILABLE) from None
    return RequestContext(ExecutionMode.ENTERPRISE, clock(), principal)


def require_local_chat(mode: ExecutionMode) -> None:
    if mode is not ExecutionMode.LOCAL:
        raise IdentityError(IdentityIssue.DISABLED)
