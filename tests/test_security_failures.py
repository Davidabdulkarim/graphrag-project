"""Combined enterprise failures across publication, authority, exchange and audit."""

from dataclasses import asdict, replace
from uuid import uuid4

import pytest

from graphrag import graph_retriever as g
from graphrag.audit import AuditEventType as Kind, AuditOutcome, AuditReason
from graphrag.conversation import ConversationError
from graphrag.governance import OfflineScript
from graphrag.identity import BusinessRole as Role
from test_audit import recorder
from test_enterprise_conversation import EMP, Op, environment, script, unexpected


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
