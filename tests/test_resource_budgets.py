"""Enterprise admission and visibility under high fan-out."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from graphrag import chatbot
from graphrag.audit import AuditEventType as Kind, AuditOutcome, AuditReason, AuditUnavailable
from graphrag.authorization import AccessDenied, AuthorizedGraphRetriever
from graphrag.conversation import ConversationError
from graphrag.governance import OfflineScript
from graphrag.synthetic_data.generator import initial_counts
from integration.publication_fixture import TestSource
from test_audit import recorder
from test_authorization import (
    COLLAB, NOW, _assignment, data, g, graph_session, reader, setup_authority,
)
from test_enterprise_conversation import EMP, Op, environment, script, unexpected
from test_governed_ingestion import CONFIG, SPEC, Graph, controller, generate_initial_dataset


@pytest.mark.parametrize("schema, attempts", [(True, 4), (False, 4), (False, 3)])
def test_retry_limit_is_per_logical_read(schema, attempts):
    session, tx = graph_session()
    publisher = TestSource(session, NOW)
    context, facts = setup_authority()
    authority = Mock()
    authority.snapshot.return_value = facts

    def retry(callback):
        for _ in range(attempts):
            result = callback(tx)
        return result

    def run():
        with publisher.graph.bind(clock=lambda: NOW).session() as bound:
            if schema or attempts == 3:
                session.execute_read.side_effect = retry
            api = AuthorizedGraphRetriever(bound, context=context, source=authority, purpose=COLLAB)
            session.execute_read.side_effect = retry
            api.get_employee_skills("Alice")
            api.get_employee_skills("Alice")

    if attempts == 4:
        with pytest.raises(AccessDenied, match="Requested information is unavailable"):
            run()
    else:
        run()
    events = publisher.journal.snapshot()
    reads = [e for e in events if e.kind == Kind.RETRIEVAL]
    assert len(reads) == (0 if schema else 1 if attempts == 4 else 2)
    assert authority.snapshot.call_count == len(reads) * 3
    assert tx.run.call_count == (3 if schema or attempts == 3 else 1) + 6 * len(reads)
    if attempts == 4:
        event = events[-1] if schema else reads[0]
        assert event.outcome == AuditOutcome.DENIED and event.reason == AuditReason.RESOURCE_LIMIT
    else:
        assert all(e.outcome == AuditOutcome.SUCCESS for e in reads)


@pytest.mark.parametrize("count", [99, 100, 101, 501])
def test_hidden_rows_do_not_consume_staffing_budget(count):
    context, facts = setup_authority()
    keys = [f"V{i:04}" for i in range(count)]
    facts = replace(facts, directory=facts.directory | set(keys))
    rows = data()
    rows[g._ASSIGNMENTS] = [_assignment(k) for k in reversed(keys)]

    def staffing():
        api, _, _ = reader((context, facts), rows)
        return api.get_project_staffing("Atlas").value

    expected = staffing()
    rows[g._ASSIGNMENTS][:0] = [_assignment(f"A{i}") for i in range(500)]
    assert staffing() == expected
    assert [a.employee.employee_id for a in expected.assignments] == keys[:100]
    assert expected.truncated == (count > 100)


@pytest.mark.parametrize("stage", [Kind.IDENTITY, Kind.PROVIDER_STEP, Kind.QUESTION])
def test_active_time_includes_authentication_provider_and_journal(monkeypatch, stage):
    store, audit = recorder()
    chat, _, _, tx, _ = environment(audit=audit)
    now = 0.0
    monkeypatch.setattr(chatbot, "monotonic", lambda: now)
    commit = store._commit

    def slow(event):
        nonlocal now
        commit(event)
        if event.kind == stage:
            now = chatbot.ACTIVE_SECONDS

    monkeypatch.setattr(store, "_commit", slow)
    with pytest.raises(ConversationError, match="unavailable"):
        chat.ask(f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
    assert chat._state.focus is None
    assert chat.remaining_requests == 20 - {Kind.IDENTITY: 0, Kind.PROVIDER_STEP: 1, Kind.QUESTION: 2}[stage]
    if stage == Kind.IDENTITY:
        tx.run.assert_not_called()
    last = store.snapshot()[-1]
    assert last.kind == (Kind.RELEASE_BLOCKED if stage == Kind.QUESTION else Kind.QUESTION)
    assert last.reason == AuditReason.RESOURCE_LIMIT and last.outcome == AuditOutcome.DENIED


@pytest.mark.parametrize("delay", [299, 300])
def test_only_caller_wait_pauses_active_time(monkeypatch, delay):
    now = 0
    monkeypatch.setattr(chatbot, "monotonic", lambda: now)
    chat, *_ = environment()

    def reply(_):
        nonlocal now
        now += delay
        return f"Skills of {EMP}?"

    plan = script(Op.SKILLS, EMP)
    if delay < 300:
        assert "sql" in chat.ask("?", reply, script=plan)
    else:
        with pytest.raises(ConversationError):
            chat.ask("?", reply, script=plan)
        assert chat.remaining_requests == 20


def test_repeated_saturation_preserves_completed_events_and_cleanup():
    store, audit = recorder(8)
    chat, *_ = environment(audit=audit)
    for _ in range(6):
        chat.reset()
    completed = store.snapshot()
    assert len(completed) == 8
    for _ in range(100):
        with pytest.raises(AuditUnavailable):
            with audit.record(Kind.OPEN):
                pytest.fail("admitted at capacity")
    chat.reset()
    chat.close()
    assert store.snapshot() == completed and store.lost == 102
    assert chat._state.owner is None


def test_batch_size_does_not_change_verified_content():
    config = CONFIG.model_copy(update={"counts": CONFIG.counts.model_copy(update={"employees": 160})})
    dataset = generate_initial_dataset(config)
    results = []
    for batch in (100, 500, 1000):
        graph = Graph()
        result = controller({"a": graph}).build_candidate(
            dataset, SPEC, expected_counts=initial_counts(config), batch_size=batch,
        )
        results.append((result.publication.input_sha256, graph.writes))
    assert len({digest for digest, _ in results}) == 1
    assert results[0][1] > results[1][1] >= results[2][1]


def test_exhausted_second_read_cannot_release_partial_answer():
    journal, audit = recorder()
    chat, _, _, tx, _ = environment(audit=audit)
    publisher = chat._dependencies[0].source
    attempts = 0

    def retry_technologies(callback):
        nonlocal attempts
        result = callback(tx)
        if tx.run.call_args.args[0] == g._EMPLOYEE_TECHNOLOGIES:
            attempts += 1
            for _ in range(3):
                result = callback(tx)
                attempts += 1
        return result

    publisher.session.execute_read.side_effect = retry_technologies
    plan = OfflineScript((script(Op.SKILLS, EMP).calls[0],
                          replace(script(Op.TECHNOLOGIES, EMP).calls[0], id="second")))
    with pytest.raises(ConversationError, match="unavailable"):
        chat.ask(f"Skills and technologies for {EMP}?", unexpected, script=plan)
    assert attempts == 3 and chat.remaining_requests == 18
    assert chat._state.focus is None
    events = journal.snapshot()
    assert events[-1].reason == AuditReason.RESOURCE_LIMIT
    assert [e.outcome for e in events if e.kind == Kind.RETRIEVAL and e.operation == Op.TECHNOLOGIES] == [
        AuditOutcome.DENIED,
    ]
