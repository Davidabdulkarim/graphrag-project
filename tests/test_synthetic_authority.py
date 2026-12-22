from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from graphrag.authorization.contracts import (
    AccessDenied, AccessPurpose, AuthorizationFacts, AuthorizationRequest, EmploymentStatus, Operation,
)
from graphrag.identity import (
    AuthenticatedPrincipal, BusinessRole, ExecutionMode, IdentityError, PrincipalId, RequestContext,
)
from graphrag.synthetic_authority import Account, Mandate, SyntheticAuthority

NOW = datetime(2026, 12, 22, 23, 58, tzinfo=UTC)
END = NOW + timedelta(minutes=5)
OWNER = PrincipalId("issuer", "alice")
EMPLOYEE = AuthenticatedPrincipal(OWNER, frozenset({BusinessRole.EMPLOYEE}), NOW, END, "EMP-000001")
ACCOUNT = Account(EMPLOYEE, True)
CONTEXT = RequestContext(ExecutionMode.ENTERPRISE, NOW, EMPLOYEE)
PURPOSE = AccessPurpose.COLLABORATION
REQUEST = AuthorizationRequest(Operation.SKILLS, PURPOSE, "Employee", EMPLOYEE.employee_id)
FACTS = AuthorizationFacts(OWNER, PURPOSE, NOW, END, NOW.date(), EmploymentStatus.ACTIVE, "synthetic")
MANDATE = Mandate(EMPLOYEE, FACTS)


def source(accounts=(ACCOUNT,), mandates=(MANDATE,), clock=lambda: NOW):
    return SyntheticAuthority(lambda: accounts, lambda: mandates, "synthetic", clock)


@pytest.mark.parametrize("accounts", [
    (), (ACCOUNT, ACCOUNT), (Account(EMPLOYEE, False),), (Account(EMPLOYEE, 1),),
    (Account(replace(EMPLOYEE, employee_id=None), True),),
    (Account(replace(EMPLOYEE, roles=frozenset()), True),),
    (Account(replace(EMPLOYEE, identity=PrincipalId("other", "alice")), True),),
    (Account(replace(EMPLOYEE, valid_from=NOW + timedelta(seconds=1)), True),),
])
def test_account_eligibility(accounts):
    with pytest.raises(IdentityError):
        source(accounts).account(OWNER)
    with pytest.raises(AccessDenied):
        source(accounts).snapshot(CONTEXT, REQUEST)


def test_matching_roleless_mandate_cannot_authorize():
    empty = replace(EMPLOYEE, roles=frozenset())
    authority = source((Account(empty, True),), (Mandate(empty, FACTS),))
    with pytest.raises(AccessDenied):
        authority.snapshot(replace(CONTEXT, principal=empty), REQUEST)


@pytest.mark.parametrize("changes", [
    dict(status=EmploymentStatus.TERMINATED), dict(identity=PrincipalId("issuer", "bob")),
    dict(purpose=AccessPurpose.HR), dict(namespace="other"),
    dict(business_date=END.date()), dict(valid_from=NOW + timedelta(seconds=1)),
    dict(valid_from=NOW - timedelta(seconds=1), valid_until=NOW),
])
def test_invalid_mandate(changes):
    with pytest.raises(AccessDenied):
        source(mandates=(Mandate(EMPLOYEE, replace(FACTS, **changes)),)).snapshot(CONTEXT, REQUEST)


def test_refresh_conflict_revocation_and_exclusive_rollover():
    mandates = Mock(return_value=(MANDATE,))
    clock = Mock(return_value=NOW)
    authority = SyntheticAuthority(lambda: (ACCOUNT,), mandates, "synthetic", clock)
    assert authority.snapshot(CONTEXT, REQUEST).valid_until == NOW + timedelta(minutes=2)
    for mandates.return_value in ((MANDATE, MANDATE), (), (Mandate(replace(EMPLOYEE, employee_id="x"), FACTS),)):
        with pytest.raises(AccessDenied):
            authority.snapshot(CONTEXT, REQUEST)
    mandates.return_value = (MANDATE,)
    clock.return_value = NOW + timedelta(minutes=2)
    with pytest.raises(AccessDenied):
        authority.snapshot(CONTEXT, REQUEST)
    clock.return_value = NOW
    mandates.side_effect = RuntimeError("private source failure")
    with pytest.raises(AccessDenied) as exc:
        authority.snapshot(CONTEXT, REQUEST)
    assert "private" not in str(exc.value)


def test_expiry_during_lookup_and_shorter_principal():
    short = replace(EMPLOYEE, valid_until=NOW + timedelta(seconds=1))
    context = replace(CONTEXT, principal=short)
    assert source().snapshot(context, REQUEST).valid_until == short.valid_until
    with pytest.raises(AccessDenied):
        source(clock=Mock(side_effect=[NOW, short.valid_until])).snapshot(context, REQUEST)
