"""Trusted synthetic account and mandate inputs, independent of graph and IdP claims."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from graphrag.authorization.contracts import (
    AccessDenied, AuthorizationFacts, AuthorizationRequest, EmploymentStatus,
)
from graphrag.identity import (
    AuthenticatedPrincipal, ExecutionMode, IdentityError, IdentityIssue, PrincipalId, RequestContext,
)


@dataclass(frozen=True, slots=True, repr=False)
class Account:
    assignment: AuthenticatedPrincipal
    enabled: bool


@dataclass(frozen=True, slots=True, repr=False)
class Mandate:
    assignment: AuthenticatedPrincipal
    facts: AuthorizationFacts


class SyntheticAuthority:
    """Read fresh immutable owner exports on every check. UTC is the fixture calendar."""

    def __init__(self, accounts: Callable[[], tuple[Account, ...]],
                 mandates: Callable[[], tuple[Mandate, ...]], namespace: str,
                 clock: Callable[[], datetime]):
        self._accounts = accounts
        self._mandates = mandates
        self._namespace = namespace
        self._clock = clock

    def account(self, identity: PrincipalId) -> AuthenticatedPrincipal:
        try:
            rows = self._accounts()
            if type(rows) is not tuple or any(type(r) is not Account or
                    type(r.assignment) is not AuthenticatedPrincipal for r in rows):
                raise ValueError()
            row, = (r for r in rows if r.assignment.identity == identity)
            assignment = row.assignment
            now = self._clock()
            if (row.enabled is not True or not assignment.employee_id or not assignment.roles
                    or now.tzinfo is not UTC or not assignment.valid_from <= now < assignment.valid_until):
                raise ValueError()
            return assignment
        except Exception:
            raise IdentityError(IdentityIssue.NOT_CURRENT) from None

    def snapshot(self, context: RequestContext, request: AuthorizationRequest) -> AuthorizationFacts:
        try:
            if (type(context) is not RequestContext or context.mode is not ExecutionMode.ENTERPRISE
                    or type(request) is not AuthorizationRequest):
                raise AccessDenied()
            principal = context.principal
            rows = self._mandates()
            if type(rows) is not tuple or any(type(r) is not Mandate or
                    type(r.facts) is not AuthorizationFacts for r in rows):
                raise AccessDenied()
            row, = (r for r in rows if r.facts.identity == principal.identity
                    and r.facts.purpose is request.purpose and r.facts.namespace == self._namespace)
            facts = row.facts
            assignment = self.account(principal.identity)
            now = self._clock()
            if (type(row.assignment) is not AuthenticatedPrincipal or row.assignment != assignment
                    or (principal.employee_id, principal.roles) != (assignment.employee_id, assignment.roles)
                    or facts.status is not EmploymentStatus.ACTIVE or now.tzinfo is not UTC
                    or facts.business_date != now.date() or now < context.created_at):
                raise AccessDenied()
            midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
            start = max(principal.valid_from, assignment.valid_from, facts.valid_from)
            end = min(principal.valid_until, assignment.valid_until, facts.valid_until, midnight)
            if not start <= now < end:
                raise AccessDenied()
            return replace(facts, valid_from=start, valid_until=end)
        except Exception:
            raise AccessDenied() from None
