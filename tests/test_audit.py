"""Offline audit schema, capacity and exception guarantees."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from uuid import UUID, uuid4

import pytest

from graphrag.audit import (
    AuditEvent, AuditEventType as Kind, AuditOutcome as Outcome, AuditRecorder, AuditUnavailable,
    ConfigurationReference, InMemoryAuditJournal,
)


def recorder(capacity=100):
    journal = InMemoryAuditJournal(capacity)
    return journal, AuditRecorder(journal, ConfigurationReference(1, 2))


@pytest.mark.parametrize("value", [0, -1, True, "secret", 1.0, None])
def test_invalid_configuration(value):
    with pytest.raises(ValueError):
        InMemoryAuditJournal(value)
    with pytest.raises(ValueError):
        ConfigurationReference(1, value)


@pytest.mark.parametrize("fields", [
    {"operation": "private"}, {"purpose": "private"}, {"event_id": UUID(int=0)},
    {"started_at": datetime(2026, 1, 1)}, {"request_id": "private"}, {"reason": "private"},
    {"revision": True}, {"previous_id": uuid4()}, {"outcome": "success"}, {"kind": "open"},
    {"publication_id": uuid4()}, {"kind": Kind.WITHDRAW, "conversation_id": uuid4()},
])
def test_closed_schema(fields):
    event = AuditEvent(Kind.OPEN, ConfigurationReference(1, 1), Outcome.SUCCESS)
    with pytest.raises(ValueError):
        replace(event, **fields)


def test_order_capacity_and_immutable_snapshot():
    journal, audit = recorder(2)
    with pytest.raises(ValueError):
        with audit.record(Kind.OPEN, raw="private"):
            pytest.fail()
    with audit.record(Kind.OPEN) as outer:
        with audit.record(Kind.IDENTITY) as inner:
            inner.finish(Outcome.SUCCESS, request_id=uuid4())
        snapshot = journal.snapshot()
        with pytest.raises(AuditUnavailable):
            with audit.record(Kind.BUILD):
                pytest.fail()
        with audit.record(Kind.WITHDRAW) as protective:
            protective.finish(Outcome.SUCCESS)
        outer.finish(Outcome.SUCCESS)
    assert journal.lost == 2 and snapshot == (inner.event,)
    assert journal.snapshot() == (inner.event, outer.event)
    assert inner.event.event_id != outer.event.event_id
    with pytest.raises(FrozenInstanceError):
        inner.event.reason = "private"


def test_concurrent_reservations_cannot_overbook():
    journal, audit = recorder(8)

    def attempt(_):
        try:
            with audit.record(Kind.BUILD) as ticket:
                ticket.finish(Outcome.SUCCESS)
            return True
        except AuditUnavailable:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(64))) == 8
    assert len({event.event_id for event in journal.snapshot()}) == 8
    assert journal.lost == 56


def test_failure_and_interrupt_preserve_caller_and_hide_diagnostics():
    journal, audit = recorder()
    for failure in (RuntimeError("private"), KeyboardInterrupt()):
        with pytest.raises(type(failure)) as caught:
            with audit.record(Kind.REPLAY):
                raise failure
        assert caught.value is failure
    assert [event.outcome for event in journal.snapshot()] == [Outcome.FAILED, Outcome.UNKNOWN]
