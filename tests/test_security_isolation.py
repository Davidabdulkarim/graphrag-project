"""Interleaved synthetic owners, separate sessions, shared journal and pinned graph."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, replace
from threading import Barrier, Event
from uuid import uuid4

import pytest

from graphrag.audit import AuditEventType as Kind, AuditOutcome
from graphrag.conversation import ConversationError
from graphrag.publication import ReaderResource
from test_audit import recorder
from test_authorization import _related, g, node
from test_enterprise_conversation import EMP, Op, environment, script, unexpected


def participant(index, audit, barrier, shared):
    chat, identity, authority, tx, rows = environment(audit=audit, issuer=f"issuer-{index}")
    publisher = chat._dependencies[0].source
    if shared is not None:
        publisher.active = shared.active
        publisher.generation = shared.generation
    facts = replace(authority.snapshot.return_value, skills=frozenset({f"skill-{index}"}))
    authority.snapshot.return_value = facts
    rows[g._EMPLOYEE_SKILLS] = [
        dict(_related(node("Skill", f"skill-{k}", category="Synthetic")), proficiency="expert", years_experience=4)
        for k in range(barrier.parties)
    ]
    run = tx.run.side_effect
    arrived = Event()

    def synchronized(query, **params):
        if query == g._EMPLOYEE_SKILLS and not arrived.is_set():
            arrived.set()
            barrier.wait(timeout=10)
        return run(query, **params)

    tx.run.side_effect = synchronized
    return chat, identity, publisher, arrived


def test_parallel_issuers_share_no_evidence_or_budget(caplog):
    journal, audit = recorder(200)
    barrier = Barrier(4)
    first = participant(0, audit, barrier, None)
    actors = [first] + [participant(i, audit, barrier, first[2]) for i in range(1, barrier.parties)]
    plan = script(Op.SKILLS, EMP)

    def ask(actor):
        return actor[0].ask(f"Skills of {EMP}?", unexpected, script=plan)

    with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
        answers = list(pool.map(ask, actors))
    requests = set()
    for i, (chat, _, publisher, arrived) in enumerate(actors):
        assert arrived.is_set() and chat.remaining_requests == 18
        assert [k for k in range(len(actors)) if f"skill-{k}" in answers[i]] == [i]
        events = [e for e in journal.snapshot() if e.conversation_id == chat.conversation_id]
        question, = [e for e in events if e.kind == Kind.QUESTION]
        assert question.outcome == AuditOutcome.SUCCESS and question.request_id is not None
        assert question.publication_id == publisher.active.publication_id
        assert all(e.request_id == question.request_id for e in events[2:])
        assert question.request_id not in requests
        requests.add(question.request_id)
    traces = repr([asdict(e) for e in journal.snapshot()]) + caplog.text
    for marker in (EMP, "issuer-", "skill-", "Skills of", "Synthetic"):
        assert marker not in traces
    chat, identity, *_ = first
    other = actors[1][1].current_principal.return_value
    identity.current_principal.return_value = other
    for action in (chat.reset, chat.close, lambda: ask(first)):
        with pytest.raises(ConversationError):
            action()
    assert chat.remaining_requests == 18
    assert "skill-1" in ask(actors[1])
    assert actors[1][0].remaining_requests == 16 and journal.lost == 0


def test_generation_change_while_closing_session_rejects_output():
    chat, _, _, tx, _ = environment()
    publisher = chat._dependencies[0].source
    closing, resume, closed = Event(), Event(), Event()

    @contextmanager
    def delayed(publication, generation):
        try:
            yield ReaderResource(generation, publisher.session)
        finally:
            if any(call.args[0] == g._EMPLOYEE_SKILLS for call in tx.run.call_args_list):
                closing.set()
                if not resume.wait(10):
                    raise TimeoutError()
                closed.set()

    publisher.open_reader = delayed
    with ThreadPoolExecutor(max_workers=1) as pool:
        answer = pool.submit(chat.ask, f"Skills of {EMP}?", unexpected, script=script(Op.SKILLS, EMP))
        try:
            assert closing.wait(10)
            with pytest.raises(ConversationError, match="busy"):
                chat.reset()
            publisher.generation = uuid4()
        finally:
            resume.set()
        with pytest.raises(ConversationError, match="unavailable"):
            answer.result(timeout=10)
    assert closed.is_set() and chat._state.focus is None and chat.remaining_requests == 19
