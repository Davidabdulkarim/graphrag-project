"""Offline identity contracts and application boundaries."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from graphrag import chatbot, cli, database
from graphrag.identity import (
    AuthenticatedPrincipal, BusinessRole as Role, ExecutionMode, IdentityError,
    IdentityIssue, PrincipalId, RequestContext, enterprise_context, local_context,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(hours=1)


@pytest.fixture
def principals():
    assignments = {
        "Alice": (Role.EMPLOYEE,),
        "Bob": (Role.EMPLOYEE, Role.PROJECT_MANAGER),
        "Clara": (Role.EMPLOYEE, Role.DEPARTMENT_MANAGER),
        "David": (Role.EMPLOYEE, Role.HR_SPECIALIST),
        "Eva": (Role.PLATFORM_ADMINISTRATOR,),
        "Unassigned": (),
    }
    return {
        name: AuthenticatedPrincipal(
            PrincipalId("issuer.test", name), frozenset(roles), START, END,
            f"EMP-{index:06}" if Role.EMPLOYEE in roles else None,
        )
        for index, (name, roles) in enumerate(assignments.items(), 1)
    }


def test_identity_and_roles(principals):
    eva = principals["Eva"]
    assert eva.identity == PrincipalId("issuer.test", "Eva")
    assert eva.identity != PrincipalId("another.test", "Eva")
    assert eva.identity != PrincipalId("issuer.test", "eva")
    assert eva.roles == frozenset({Role.PLATFORM_ADMINISTRATOR})
    assert eva.employee_id is None and not principals["Unassigned"].roles
    employee = replace(eva, roles=eva.roles | {Role.EMPLOYEE}, employee_id=" EMP-a ")
    assert employee.identity == eva.identity and employee.employee_id == " EMP-a "
    assert len(employee.roles) == 2 and len(eva.roles) == 1
    assert replace(employee, employee_id=None).employee_id is None
    with pytest.raises(FrozenInstanceError):
        employee.identity.subject = "other"
    with pytest.raises(FrozenInstanceError):
        employee.employee_id = None
    with pytest.raises(AttributeError):
        employee.roles.add(Role.HR_SPECIALIST)


@pytest.mark.parametrize("value", [None, 42, "", "   ", "\ud800"])
def test_invalid_identifiers(value):
    with pytest.raises(IdentityError):
        PrincipalId(value, "subject")
    with pytest.raises(IdentityError):
        PrincipalId("issuer", value)


@pytest.mark.parametrize("change", [
    {"identity": "private-value"}, {"roles": {"employee"}}, {"roles": frozenset({"employee"})},
    {"roles": frozenset({"private-value"})}, {"employee_id": 1}, {"employee_id": " "},
    {"valid_from": START.replace(tzinfo=None)}, {"valid_until": START}, {"valid_from": END},
])
def test_invalid_principal(principals, change):
    with pytest.raises(IdentityError) as error:
        replace(principals["Bob"], **change)
    assert error.value.issue is IdentityIssue.INVALID
    assert "private-value" not in repr(error.value)


def test_current_snapshot_and_redaction(principals):
    principal = principals["Clara"]
    provider = Mock()
    provider.current_principal.return_value = principal
    for now in (START, END - timedelta(microseconds=1)):
        context = enterprise_context(provider, clock=lambda: now.astimezone(timezone(timedelta(hours=2))))
        assert context.created_at == now and context.created_at.tzinfo is UTC
        assert context.principal is principal
        assert context.mode is ExecutionMode.ENTERPRISE
        with pytest.raises(FrozenInstanceError):
            context.mode = ExecutionMode.LOCAL
        for private in ("issuer.test", "Clara", principal.employee_id):
            assert private not in repr((context, principal, principal.identity))
    for now in (START - timedelta(microseconds=1), END):
        with pytest.raises(IdentityError) as error:
            enterprise_context(provider, clock=lambda: now)
        assert error.value.issue is IdentityIssue.NOT_CURRENT
    assert provider.current_principal.call_count == 4


def test_context_invariants(principals):
    assert local_context(clock=lambda: START).principal is None
    for mode, value in [(ExecutionMode.LOCAL, principals["Alice"]), ("local", None),
                        (ExecutionMode.ENTERPRISE, None), (ExecutionMode.ENTERPRISE, object())]:
        with pytest.raises(IdentityError):
            RequestContext(mode, START, value)
    with pytest.raises(IdentityError):
        local_context(clock=lambda: START.replace(tzinfo=None))


def test_provider_errors():
    provider = Mock()
    for failure, issue in [(OSError("private"), IdentityIssue.UNAVAILABLE),
                           (IdentityError(IdentityIssue.MISSING), IdentityIssue.MISSING)]:
        provider.current_principal.side_effect = failure
        with pytest.raises(IdentityError) as error:
            enterprise_context(provider)
        assert error.value.issue is issue and "private" not in str(error.value)
    provider.current_principal.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        enterprise_context(provider)


def test_no_enterprise_resources(monkeypatch, capsys):
    for obj, attr in [(cli, "open_provider"), (cli, "load_local_database"), (database.GraphDatabase, "driver")]:
        monkeypatch.setattr(obj, attr, lambda *a, **kw: pytest.fail("unexpected resource"))
    assert cli._chat(mode=ExecutionMode.ENTERPRISE, live=True, allow_paid=True,
                     confirm_gemini_free_tier=False, max_requests=2) == 1
    assert IdentityIssue.DISABLED.value in capsys.readouterr().err


def test_chat_rejects_context_before_work(principals):
    provider, session = Mock(), Mock()
    enterprise = RequestContext(ExecutionMode.ENTERPRISE, START, principals["David"])
    factory = Mock(side_effect=[enterprise, None, OSError("private"), IdentityError(IdentityIssue.MISSING)])
    chat = chatbot.Chat(provider, session, context_factory=factory, max_requests=2)
    chat.focus = (chatbot.rm.EntityIdentity("Employee", "EMP-000001"),)
    focus = chat.focus
    for issue in (IdentityIssue.DISABLED, IdentityIssue.INVALID, IdentityIssue.UNAVAILABLE, IdentityIssue.MISSING):
        with pytest.raises(chatbot.ChatError) as error:
            chat.ask("Skills?", pytest.fail)
        assert str(error.value) == issue.value
        assert chat.focus is focus and chat.remaining_requests == 2
    assert not provider.mock_calls and not session.mock_calls


def test_one_snapshot_per_logical_question(monkeypatch):
    contexts = []
    factory = Mock(side_effect=lambda: local_context(clock=lambda: START))
    chat = chatbot.Chat(Mock(), Mock(), context_factory=factory, clock=lambda: 10)

    def observe(question, text, reply):
        contexts.append(question.context)
        assert question.deadline == 10 + chatbot.ACTIVE_SECONDS
        assert replace(question).context is question.context
        question.restart_exchange(chatbot._Target("Employee", "id", "EMP-000001"))
        assert question.context is contexts[-1]
        return "done"

    monkeypatch.setattr(chat, "_ask", observe)
    for _ in range(2):
        assert chat.ask("Skills?", pytest.fail) == "done"
    assert factory.call_count == 2
    assert contexts[0].request_id != contexts[1].request_id
