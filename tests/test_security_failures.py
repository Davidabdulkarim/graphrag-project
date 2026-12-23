"""Combined enterprise failures across publication, authority, exchange and audit."""

from dataclasses import asdict, replace
from datetime import timedelta
from uuid import uuid4

import pytest

from graphrag import conversation, graph_retriever as g
from graphrag.authorization import AccessDenied, retrieval
from graphrag.audit import AuditEventType as Kind, AuditOutcome, AuditReason
from graphrag.conversation import ConversationError
from graphrag.governance import OfflineScript
from graphrag.identity import BusinessRole as Role
from test_audit import recorder
from test_authorization import NOW, reader, setup_authority
from test_enterprise_conversation import APPROVAL, DEST, EMP, PROJECT, Op, environment, script, unexpected


@pytest.mark.parametrize("expires", ["skills", "refreshed_resolution", "principal", "publication", "approval"])
def test_policy_work_outlasts_grant_after_audit(monkeypatch, expires):
    journal, audit = recorder()
    now = NOW
    deadline = NOW + timedelta(seconds=30)
    external = expires == "approval"
    approval = replace(APPROVAL, valid_until=deadline)
    chat, identity, source, _, _ = environment(
        audit=audit, clock=lambda: now, approval=lambda *_: approval,
    )
    if expires == "publication":
        publisher = chat._dependencies[0].source
        publisher.active = replace(publisher.active, valid_until=deadline)
    if expires == "principal":
        principal = identity.current_principal.return_value
        identity.current_principal.return_value = replace(principal, valid_until=deadline)

    def snapshot(context, request):
        facts = source.snapshot.return_value
        if expires == "skills" and request.operation == Op.SKILLS:
            return replace(facts, valid_until=deadline)
        if (expires == "refreshed_resolution" and request.operation == Op.RESOLVE
                and journal.snapshot()[-1].kind == Kind.QUESTION):
            return replace(facts, valid_until=deadline)
        return facts

    source.snapshot.side_effect = snapshot
    authorize = conversation.authorize

    def delayed(context, request, facts, **kwargs):
        nonlocal now
        decision = authorize(context, request, facts, **kwargs)
        if (request.operation == (Op.CONTEXT if external else Op.SKILLS)
                and journal.snapshot()[-1].kind == (Kind.DISCLOSURE if external else Kind.QUESTION)):
            now = deadline
        return decision

    monkeypatch.setattr(conversation, "authorize", delayed)
    with pytest.raises(ConversationError, match="unavailable"):
        if external:
            chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
        else:
            chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert now == deadline and chat._state.focus is None
    events = journal.snapshot()
    if external:
        assert chat.remaining_requests == 19
        assert [e.outcome for e in events if e.kind == Kind.PROVIDER_STEP] == [
            AuditOutcome.SUCCESS, AuditOutcome.DENIED,
        ]
    else:
        assert chat.remaining_requests == 18
        assert events[-2].kind == Kind.QUESTION and events[-2].outcome == AuditOutcome.SUCCESS
        expected = AuditReason.PUBLICATION if expires == "publication" else AuditReason.AUTHORITY
        assert events[-1].kind == Kind.RELEASE_BLOCKED and events[-1].reason == expected


@pytest.mark.parametrize("expires", ["principal", "facts"])
def test_policy_work_outlasts_authority_before_business_query(monkeypatch, expires):
    context, facts = setup_authority()
    now = NOW
    deadline = NOW + timedelta(seconds=30)
    if expires == "principal":
        context = replace(context, principal=replace(context.principal, valid_until=deadline))
    else:
        facts = replace(facts, valid_until=deadline)
    api, tx, _ = reader((context, facts), clock=lambda: now)
    tx.run.reset_mock()
    authorize = retrieval.authorize

    def delayed(*args, **kwargs):
        nonlocal now
        decision = authorize(*args, **kwargs)
        now = deadline
        return decision

    monkeypatch.setattr(retrieval, "authorize", delayed)
    with pytest.raises(AccessDenied):
        api.get_employee_skills("Alice")
    assert now == deadline
    tx.run.assert_not_called()


@pytest.mark.parametrize("change", ["authority", "generation"])
def test_authority_or_generation_loss_on_retry(change):
    journal, audit = recorder()
    chat, _, source, tx, _ = environment(audit=audit)
    publisher = chat._dependencies[0].source
    attempts = []

    def retry(callback):
        result = callback(tx)
        if tx.run.call_args.args[0] == g._EMPLOYEE_SKILLS:
            attempts.append(source.snapshot.call_count)
            if change == "authority":
                facts = source.snapshot.return_value
                source.snapshot.return_value = replace(facts, skills=frozenset())
            else:
                publisher.generation = uuid4()
            return callback(tx)
        return result

    publisher.session.execute_read.side_effect = retry
    with pytest.raises(ConversationError, match="unavailable"):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert len(attempts) == 1
    assert source.snapshot.call_count == attempts[0] + (change == "authority")
    assert sum(c.args[0] == g._EMPLOYEE_SKILLS for c in tx.run.call_args_list) == 1
    events = journal.snapshot()
    read, = [e for e in events if e.kind == Kind.RETRIEVAL and e.operation == Op.SKILLS]
    assert read.outcome == AuditOutcome.DENIED and read.request_id == events[-1].request_id
    assert read.reason == (AuditReason.AUTHORITY if change == "authority" else AuditReason.PUBLICATION)
    assert events[-1].outcome == AuditOutcome.DENIED
    assert chat.remaining_requests == 19 and chat._state.focus is None


def test_saturation_and_revocation_after_completed_question(monkeypatch):
    capacity = 40
    journal, audit = recorder(capacity)
    chat, identity, *_ = environment(audit=audit)
    commit = journal._commit

    def complete(event):
        commit(event)
        if event.kind == Kind.QUESTION:
            principal = identity.current_principal.return_value
            identity.current_principal.return_value = replace(
                principal, roles=frozenset({Role.PLATFORM_ADMINISTRATOR}),
            )
            # The question is the last ordinary reservation to complete.
            for _ in range(capacity - len(journal.snapshot())):
                with audit.record(Kind.OPEN) as entry:
                    entry.finish(AuditOutcome.SUCCESS)

    monkeypatch.setattr(journal, "_commit", complete)
    with pytest.raises(ConversationError, match="unavailable"):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    completed = journal.snapshot()
    question, = [e for e in completed if e.kind == Kind.QUESTION]
    assert question.outcome == AuditOutcome.SUCCESS
    assert len(completed) == capacity and journal.lost == 1
    assert chat.remaining_requests == 18 and chat._state.focus is None
    chat.close()
    assert journal.snapshot() == completed and journal.lost == 2


def test_revocation_prevents_partial_recovery_and_sanitizes_driver_failure(caplog):
    journal, audit = recorder()
    chat, _, source, tx, _ = environment(audit=audit)
    run = tx.run.side_effect
    marker = "SYNTHETIC-PRIVATE-DRIVER-DETAIL"

    def fail(query, **params):
        if query == g._EMPLOYEE_TECHNOLOGIES:
            source.snapshot.return_value = replace(source.snapshot.return_value, skills=frozenset())
            raise g.RetrievalError(marker, category=g.RetrievalErrorCategory.RECOVERABLE_READ)
        return run(query, **params)

    tx.run.side_effect = fail
    plan = OfflineScript((script(Op.SKILLS, EMP).calls[0],
                          replace(script(Op.TECHNOLOGIES, EMP).calls[0], id="second")))
    with pytest.raises(ConversationError, match="unavailable") as exc:
        chat.ask(f"Skills and technologies for {EMP}?", unexpected, script=plan)
    events = journal.snapshot()
    assert any(e.operation == Op.SKILLS and e.outcome == AuditOutcome.SUCCESS for e in events)
    assert any(e.operation == Op.TECHNOLOGIES and e.reason == AuditReason.DATABASE for e in events)
    assert events[-1].outcome == AuditOutcome.DENIED
    assert chat.remaining_requests == 18 and chat._state.focus is None
    assert marker not in str(exc.value) + repr([asdict(e) for e in events]) + caplog.text
    assert exc.value.__cause__ is exc.value.__context__ is None
