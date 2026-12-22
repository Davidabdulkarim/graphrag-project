"""Disposable integration. No diagnostics containing questions, credentials or answers."""

from contextlib import contextmanager
import socket
import sys
import traceback
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError

from check_login import FAILED, READY, RESUME, wait
from enterprise_client import ask_skills, conversation, databases, fixture_authority
from graphrag import chatbot
from graphrag.audit import AuditEventType as Kind, AuditOutcome
from graphrag.conversation import ConversationError
from graphrag.governance import ProviderDestination
from graphrag.persistence.activity import PostgresAuditJournal


def restrict_connections():
    """Additional Python-side tripwire. Docker internal networks enforce isolation."""
    peers = {"keycloak": 8080, "postgres": 5432, "graph-a": 7687, "graph-b": 7687}
    addresses = {(info[4][0], port) for host, port in peers.items()
                 for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    allowed = addresses | set(peers.items())
    refused = []
    observed = set()

    def guard(name, args):
        if name != "socket.connect" or not isinstance(args[1], tuple):
            return
        if args[1][:2] not in allowed:
            refused.append(True)
            raise PermissionError("Unexpected network destination.")
        observed.add(args[1][1])

    sys.addaudithook(guard)
    return refused, observed


@contextmanager
def outage(engine):
    """Interrupt the real service pool without changing other clients or grants."""
    failures = []

    def fail(*args):
        failures.append(True)
        raise SQLAlchemyError("private diagnostic")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        yield
        assert failures
    finally:
        event.remove(engine, "before_cursor_execute", fail)


def denied(chat, *, destination=None):
    with pytest.raises(ConversationError) as error:
        ask_skills(chat, destination=destination)
    assert str(error.value) == "Conversation operation unavailable."


def verify_answer(answer, *, changed):
    assert "authorized view only" in answer and "[E." in answer
    original = ("Process improvement", "Talent acquisition")
    replacement = ("Changed SKL-000005", "Changed SKL-000006")
    expected, excluded = (replacement, original) if changed else (original, replacement)
    assert all(value in answer for value in expected)
    assert not any(value in answer for value in (
        *excluded, "Stakeholder management", "Coaching", "SKL-000013", "SKL-000014",
        "keycloak", "alice", "issuer", "password",
    ))


@contextmanager
def after_preparation(reader, writer, action):
    """Inject only after the actual question commit and before final release."""
    commit = PostgresAuditJournal._commit
    prepared = []

    def completed(journal, record):
        commit(journal, record)
        if record.kind is Kind.QUESTION and record.outcome in (AuditOutcome.SUCCESS, AuditOutcome.PARTIAL):
            assert reader.pool.checkedout() == writer.pool.checkedout() == 0
            action()
            prepared.append(record.event_id)

    with patch.object(PostgresAuditJournal, "_commit", completed):
        yield
    assert len(prepared) == 1


def check():
    if not __debug__:
        raise RuntimeError("Assertions required.")
    refused, observed = restrict_connections()
    authority = fixture_authority()
    with databases() as (reader, writer), conversation(authority, reader, writer) as chat:
        verify_answer(ask_skills(chat), changed=False)
        remaining = chat.remaining_requests
        with outage(writer):
            denied(chat)
        with outage(reader):
            denied(chat)
        denied(chat, destination=ProviderDestination("example", "synthetic", "isolated"))
        assert chat.remaining_requests == remaining
        with patch.object(authority, "_mandates", side_effect=TimeoutError("private diagnostic")) as lookup:
            denied(chat)
            assert lookup.called

        # Advance only the question clock. Never extend the real UTC validity
        # of an account, mandate, publication or Keycloak session.
        elapsed = chatbot.monotonic
        offset = 0

        def expire():
            nonlocal offset
            offset = chatbot.ACTIVE_SECONDS

        remaining = chat.remaining_requests
        with patch.object(chatbot, "monotonic", lambda: elapsed() + offset), after_preparation(reader, writer, expire):
            denied(chat)
        assert chat._state.focus is None and chat.remaining_requests == remaining - 2

        def switch():
            READY.touch()
            wait(RESUME)

        with after_preparation(reader, writer, switch):
            denied(chat)
        assert READY.exists() and RESUME.exists()
        assert chat._state.focus is None
        verify_answer(ask_skills(chat), changed=True)
    assert not refused and {8080, 7687} <= observed
    assert not {"openai", "google.genai"} & sys.modules.keys()


if __name__ == "__main__":
    try:
        check()
    except BaseException as exc:
        FAILED.touch()
        lines = []
        while exc:
            lines.append(type(exc).__name__)
            lines.extend(str(frame.lineno) for frame in traceback.extract_tb(exc.__traceback__)[-6:])
            exc = exc.__context__
        raise SystemExit(f"Enterprise check failed ({','.join(lines)}).") from None
