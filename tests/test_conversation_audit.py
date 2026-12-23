"""Audit at the logical read, disclosure and question boundaries."""

from dataclasses import asdict, replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason, AuditUnavailable
from graphrag.authorization import AccessDenied, AuthorizedGraphRetriever
from graphrag.conversation import ConversationError
from integration.publication_fixture import TestSource
from test_audit import recorder
from test_authorization import COLLAB, NOW, Op, graph_session, setup_authority
from test_enterprise_conversation import APPROVAL, DEST, EMP, PROJECT, environment, script, unexpected


def test_correlated_turn_keeps_business_data_out_of_audit():
    journal, audit = recorder()
    chat, _, _, _, _ = environment(audit=audit, approval=lambda *_: APPROVAL)
    answer = chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert "Delivery" in answer and answer.startswith("Partial answer")
    events = journal.snapshot()
    question = events[-1]
    assert question.kind == Kind.QUESTION and question.outcome == Outcome.PARTIAL
    assert all(e.conversation_id == chat.conversation_id and e.reference == audit.reference for e in events)
    assert all(e.request_id == question.request_id for e in events[2:])
    assert [e.kind for e in events if e.kind in (Kind.DISCLOSURE, Kind.PROVIDER_STEP)] == [
        Kind.DISCLOSURE, Kind.PROVIDER_STEP, Kind.DISCLOSURE, Kind.PROVIDER_STEP,
    ]
    reads = [e for e in events if e.kind == Kind.RETRIEVAL]
    assert [e.operation for e in reads] == [Op.RESOLVE, Op.CONTEXT]
    assert all(e.publication_id == question.publication_id and e.classification for e in reads)
    serialized = repr([asdict(e) for e in events])
    for marker in (EMP, PROJECT, "Delivery", "issuer", "example", "synthetic", "Context of", "test-graph"):
        assert marker not in serialized


def test_denied_approval_records_no_successful_step_or_charge():
    journal, audit = recorder()
    chat, *_ = environment(audit=audit)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert chat.remaining_requests == 20
    disclosure, step, question = journal.snapshot()[-3:]
    assert disclosure.kind == Kind.DISCLOSURE and disclosure.reason == Reason.NO_APPROVAL
    assert step.kind == Kind.PROVIDER_STEP and question.kind == Kind.QUESTION
    assert all(event.outcome == Outcome.DENIED for event in (disclosure, step, question))


def test_approval_expires_while_recording_preflight(monkeypatch):
    journal, audit = recorder()
    now = NOW
    approval = replace(APPROVAL, valid_until=NOW + timedelta(seconds=1))
    commit = journal._commit

    def delayed(event):
        nonlocal now
        commit(event)
        if event.kind == Kind.DISCLOSURE:
            now = approval.valid_until

    monkeypatch.setattr(journal, "_commit", delayed)
    chat, *_ = environment(audit=audit, approval=lambda *_: approval, clock=lambda: now)
    with pytest.raises(ConversationError):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    assert chat.remaining_requests == 20
    assert journal.snapshot()[-2].outcome == Outcome.DENIED


def test_withdrawal_during_question_completion_prevents_release(monkeypatch):
    journal, audit = recorder()
    chat, *_ = environment(audit=audit)
    commit = journal._commit

    def withdraw(event):
        commit(event)
        if event.kind == Kind.QUESTION:
            chat._dependencies[0].source.active = None

    monkeypatch.setattr(journal, "_commit", withdraw)
    with pytest.raises(ConversationError):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert chat._state.focus is None and chat.remaining_requests == 18
    assert journal.snapshot()[-1].kind == Kind.RELEASE_BLOCKED
    assert journal.snapshot()[-1].reason == Reason.PUBLICATION
    question, blocked = journal.snapshot()[-2:]
    assert question.outcome is Outcome.SUCCESS and blocked.outcome is Outcome.DENIED
    assert question.publication_id == blocked.publication_id and question.request_id == blocked.request_id


def test_failed_final_completion_withholds_answer_and_discards_focus(monkeypatch):
    journal, audit = recorder()
    chat, *_ = environment(audit=audit)
    commit = journal._commit
    observed = []

    def fail_question(event):
        assert not chat._lock.locked()
        if event.kind == Kind.QUESTION:
            assert chat._state.focus is not None
            with pytest.raises(ConversationError, match="busy"):
                chat.reset()
            observed.append(event.outcome)
            raise AuditUnavailable()
        commit(event)

    monkeypatch.setattr(journal, "_commit", fail_question)
    with pytest.raises(ConversationError, match="unavailable"):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert observed == [Outcome.SUCCESS]
    assert chat._state.focus is None and chat.remaining_requests == 18
    chat.close()


def test_capacity_before_disclosure_blocks_submission_but_allows_cleanup():
    journal, audit = recorder(6)
    approval = Mock(return_value=APPROVAL)
    chat, *_ = environment(audit=audit, approval=approval)
    with pytest.raises(ConversationError, match="unavailable"):
        chat.ask(f"Context of {PROJECT}?", unexpected, script=script(Op.CONTEXT, PROJECT, DEST))
    approval.assert_not_called()
    assert chat.remaining_requests == 20
    assert journal.snapshot()[-1].reason == Reason.CAPACITY
    chat.reset()
    chat.close()
    assert journal.lost == 3 and chat._state.owner is None
    assert chat._audit is None


def test_owner_denial_and_cancellation():
    journal, audit = recorder()
    chat, identity, *_ = environment(audit=audit)
    with pytest.raises(ConversationError, match="cancelled"):
        chat.ask("?", lambda _: "/cancel", script=script(Op.SKILLS, EMP))
    assert journal.snapshot()[-1].outcome == Outcome.CANCELLED
    principal = identity.current_principal.return_value
    identity.current_principal.return_value = replace(principal, identity=replace(principal.identity, issuer="other"))
    with pytest.raises(ConversationError):
        chat.reset()
    assert journal.snapshot()[-1].reason == Reason.IDENTITY


def test_retry_is_one_read_and_journal_exhaustion_blocks_next_lookup():
    journal, audit = recorder(3)
    session, tx = graph_session()
    graph = replace(TestSource(session, NOW).graph, audit=audit)
    context, facts = setup_authority()
    authority = Mock()
    authority.snapshot.return_value = facts

    def retry(callback):
        callback(tx)
        return callback(tx)

    with graph.bind(clock=lambda: NOW).session() as bound:
        reader = AuthorizedGraphRetriever(bound, context=context, source=authority, purpose=COLLAB)
        session.execute_read.side_effect = retry
        reader.get_employee_skills("Alice")
        with pytest.raises(AuditUnavailable):
            reader.get_employee_skills("Alice")
        assert authority.snapshot.call_count == 2
    assert [e.kind for e in journal.snapshot()] == [Kind.BIND, Kind.RETRIEVAL, Kind.SESSION]


def test_scope_denial_precedes_data_read():
    journal, audit = recorder()
    session, tx = graph_session()
    graph = replace(TestSource(session, NOW).graph, audit=audit)
    context, facts = setup_authority()
    authority = Mock()
    authority.snapshot.return_value = facts
    with graph.bind(clock=lambda: NOW).session() as bound:
        reader = AuthorizedGraphRetriever(bound, context=context, source=authority, purpose=COLLAB)
        tx.run.reset_mock()
        with pytest.raises(AccessDenied):
            reader.get_employee_skills("Bob")
        tx.run.assert_not_called()
    assert journal.snapshot()[1].reason == Reason.SCOPE


def test_standalone_read_expires_during_audit_completion(monkeypatch):
    now = NOW
    deadline = NOW + timedelta(seconds=1)
    journal, audit = recorder()
    session, _ = graph_session()
    graph = replace(TestSource(session, NOW).graph, audit=audit)
    context, facts = setup_authority()
    authority = Mock()
    authority.snapshot.return_value = replace(facts, valid_until=deadline)
    commit = journal._commit

    def delay(event):
        nonlocal now
        commit(event)
        if event.kind == Kind.RETRIEVAL:
            now = deadline

    monkeypatch.setattr(journal, "_commit", delay)
    with graph.bind(clock=lambda: now).session() as bound:
        reader = AuthorizedGraphRetriever(bound, context=context, source=authority, purpose=COLLAB)
        with pytest.raises(AccessDenied):
            reader.get_employee_skills("Alice")
    assert journal.snapshot()[-2].kind == Kind.RELEASE_BLOCKED
